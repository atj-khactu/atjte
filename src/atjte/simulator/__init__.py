"""The SIMULATOR (``atjte simulator [--web]``, 2026-12-11): the Strategy
Panel's look over the workspace's strategies, each REPLAYED over its own
market's history — the strategy's own template code with the settings it
has on Main, bar by bar, its fills and PnL drawn as the replay plays.

One app with the panel: the dropdown on either's title switches
(:mod:`atjte.panel.apps`), in the browser on the panel's port at
``/simulator``. A replay never trades and never touches a strategy's files:
the run is the backtester's harness (:mod:`atjte.backtester.harness`: the
template's class in a process of its own, the engine patched to a bar
simulator) on a throw-away copy of the settings. Bars come from the
panel's chart cache, fetched through the strategy's gateway on a READ-ONLY
lease when the cache is short (:mod:`atjte.panel.bars`).
"""
