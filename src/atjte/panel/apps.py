"""ONE app in several parts, picked from the dropdown on the title of any
("Strategy Panel ▾" / "Simulator ▾" / "Backtester ▾").

- In the BROWSER they share one server and one port (``atjte panel --web``,
  :mod:`atjte.panel.web`): the panel at ``/``, the Simulator at
  ``/simulator``, the Backtester at ``/backtester``, each tab's session its
  own process; the dropdown moves the tab to the other path.
- In a TERMINAL the window swaps: the app exits with ``("switch", key)``
  and :func:`run` starts the other in the same process.

The BACKTESTER IS SWITCHED OFF FOR NOW (2026-12-11, the user's call): its
code is kept, but with :func:`backtester_enabled` False it is not in the
dropdown, the server serves no ``/backtester`` and ``atjte backtester`` /
``atjte backtest`` refuse. ``ATJTE_BACKTESTER=1`` in the environment
switches it back on. The SIMULATOR IS SWITCHED OFF TOO (2026-12-15, the
user's call): not in the dropdown, no ``/simulator``; ``ATJTE_SIMULATOR=1``
switches it back on. With only the panel on, its title is no dropdown.

Both open the SAME workspace (:mod:`atjte.panel.workspaces`: the current one
of the machine's list): a template, preset or strategy one writes is on
disk where the other reads it. Re-resolved at every switch, so a workspace
chosen on the panel's Settings tab is the one the Backtester opens.
"""
from __future__ import annotations

import importlib
import os
from typing import Optional

#: key -> (title, web path, module with the App class, class name)
APPS = {
    "panel": ("Strategy Panel", "/", "atjte.panel.app", "StrategyPanelApp"),
    "simulator": ("Simulator", "/simulator", "atjte.simulator.app", "SimulatorApp"),
    "backtester": ("Backtester", "/backtester", "atjte.backtester.app", "BacktesterApp"),
}
ARROW = " ▾"
#: the environment switch that turns the Backtester on (off by default)
ENABLE_ENV = "ATJTE_BACKTESTER"
#: the environment switch that turns the Simulator on (off by default)
SIMULATOR_ENV = "ATJTE_SIMULATOR"


def backtester_enabled() -> bool:
    """The Backtester is OFF unless ``ATJTE_BACKTESTER=1`` (see the module)."""
    return os.environ.get(ENABLE_ENV, "").strip().lower() in ("1", "true", "yes", "on")


def simulator_enabled() -> bool:
    """The Simulator is OFF unless ``ATJTE_SIMULATOR=1`` (see the module)."""
    return os.environ.get(SIMULATOR_ENV, "").strip().lower() in ("1", "true", "yes", "on")


def enabled(key: str) -> bool:
    if key == "backtester":
        return backtester_enabled()
    if key == "simulator":
        return simulator_enabled()
    return key in APPS


def has_switcher() -> bool:
    """Whether the title is a dropdown (more than one app is on)."""
    return sum(enabled(k) for k in APPS) > 1


def web() -> bool:
    return "web_driver" in os.environ.get("TEXTUAL_DRIVER", "")


def title(key: str) -> str:
    """What the app's title line shows: its name, and the dropdown's arrow
    when there is one."""
    return APPS[key][0] + (ARROW if has_switcher() else "")


def open_switcher(app, current: str, at: tuple[int, int] = (0, 1)) -> None:
    """The dropdown under the title: every app, the current one marked."""
    from rich.text import Text

    from .edit_screen import open_menu
    from .theme import DIM, GREEN
    if not has_switcher():
        return
    items = []
    for key, (name, _path, _mod, _cls) in APPS.items():
        if not enabled(key):
            continue
        line = Text(("● " if key == current else "  ") + name,
                    style=f"bold {GREEN}" if key == current else "")
        if key == current:
            line.append("  open", style=DIM)
        items.append((key, line))

    def done(picked: Optional[str]) -> None:
        if picked and picked != current:
            switch(app, picked)
    open_menu(app.screen, items, at, done, highlight=current)


def switch(app, key: str) -> None:
    if not enabled(key):
        return
    if web():
        app.open_url(APPS[key][1], new_tab=False)       # the same tab, the other path
    else:
        app.exit(("switch", key))                       # run() starts the other


def app_class(key: str):
    _name, _path, module, cls = APPS[key]
    return getattr(importlib.import_module(module), cls)


def run(start: str, ws=None) -> None:
    """A terminal session: *start*, then whichever app the dropdown picks."""
    from . import workspaces
    key = start
    while True:
        ws = ws if ws is not None else workspaces.resolve()
        workspaces.activate(ws)
        result = app_class(key)(ws).run()
        if not (isinstance(result, tuple) and len(result) == 2 and result[0] == "switch"
                and enabled(result[1])):
            return
        key, ws = result[1], None          # the current workspace, as the panel left it
