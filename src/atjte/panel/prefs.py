"""The Strategy Panel's own preferences: one small JSON file in the
workspace, ``data/strategy_panel/settings.json``, shared by every tab.

- ``font_size``: the browser version's. The page reads it when it loads (the
  terminal in the page is built at that size), so a change is applied by
  reloading the page. In a terminal the font is the terminal's own.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Optional

#: the sizes offered on the Settings screen, in CSS pixels
FONT_SIZES = (12, 13, 14, 15, 16, 18, 20, 22)
DEFAULT_FONT_SIZE = 16


def path(ws) -> Path:
    return ws.data_dir / "strategy_panel" / "settings.json"


def _read(ws) -> dict:
    try:
        d = json.loads(path(ws).read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _write(ws, **values) -> None:
    """Merge *values* into the file: written whole, then swapped in, so a
    page loading meanwhile never reads half a file."""
    d = _read(ws)
    d.update(values)
    p = path(ws)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(d, indent=2), encoding="utf-8")
    tmp.replace(p)


def font_size(ws) -> int:
    v = _read(ws).get("font_size")
    return v if isinstance(v, int) and v in FONT_SIZES else DEFAULT_FONT_SIZE


def set_font_size(ws, size: int) -> None:
    if size not in FONT_SIZES:
        raise ValueError(f"font size {size} is not one of {FONT_SIZES}")
    _write(ws, font_size=size)



# ── the base currency: the accounts' NAV and the totals are shown in it ─────
#: the choices on the Settings tab (a USD stable coin counts as USD)
BASE_CURRENCIES = ("USD", "EUR")
DEFAULT_BASE_CURRENCY = "USD"


def base_currency(ws) -> str:
    v = _read(ws).get("base_currency")
    return v if isinstance(v, str) and v in BASE_CURRENCIES else DEFAULT_BASE_CURRENCY


def set_base_currency(ws, ccy: str) -> None:
    ccy = str(ccy or "").strip().upper()
    if ccy not in BASE_CURRENCIES:
        raise ValueError(f"base currency {ccy or '(none)'} is not one of "
                         f"{', '.join(BASE_CURRENCIES)}")
    _write(ws, base_currency=ccy)


# ── favorite TEMPLATES (by template name): first in New Strategy's menu ──────
def favorites(ws) -> list[str]:
    """The favorite templates' names, in the order they were starred."""
    v = _read(ws).get("favorites")
    return [str(x) for x in v if isinstance(x, str)] if isinstance(v, list) else []


def is_favorite(ws, name: str) -> bool:
    return name in favorites(ws)


def set_favorite(ws, name: str, on: bool) -> None:
    """Star (*on*) or unstar the template *name*."""
    favs = favorites(ws)
    if on and name not in favs:
        favs.append(name)
    elif not on:
        favs = [f for f in favs if f != name]
    _write(ws, favorites=favs)
