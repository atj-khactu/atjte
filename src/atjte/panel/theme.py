"""The Strategy Panel's colours and the small text helpers its screens share."""
from __future__ import annotations

from rich.text import Text

GREEN, RED, AMBER, DIM = "#00ffc2", "#ff6b6b", "#fbbf24", "#9e9e9e"


def num(v, nd: int = 2) -> str:
    return "—" if v is None else f"{v:,.{nd}f}"


def signed(v, nd: int = 2) -> Text:
    if v is None:
        return Text("—", style=DIM, justify="right")
    return Text(f"{v:+,.{nd}f}".replace("-", "−"), style=GREEN if v >= 0 else RED,
                justify="right")


def right(s, style: str = "") -> Text:
    return Text(str(s), style=style, justify="right")


def age(s) -> str:
    if s is None:
        return "—"
    if s < 90:
        return f"{s:.0f}s"
    if s < 5400:
        return f"{s / 60:.0f} min"
    if s < 2 * 86400:
        return f"{s / 3600:.1f} h"
    return f"{s / 86400:.1f} d"
