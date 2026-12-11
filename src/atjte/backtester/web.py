"""The Backtester in the browser: the STRATEGY PANEL's server
(:mod:`atjte.panel.web`) serves it at ``/backtester`` on the panel's port —
one server, one port, both apps (:mod:`atjte.panel.apps`, the dropdown on
either's title). ``atjte backtester --web`` starts that server and opens the
Backtester's page.
"""
from __future__ import annotations

from ..panel import apps
from ..panel import web as panel_web

DEFAULT_PORT = panel_web.DEFAULT_PORT
PATH = apps.APPS["backtester"][1]


def make_server(ws, port: int = DEFAULT_PORT, **kw):
    return panel_web.make_server(ws, port, **kw)
