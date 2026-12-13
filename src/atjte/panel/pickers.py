"""The panel's choice fields:

- :class:`Dropdown` — every choice in a form (a strategy's settings, a
  gateway's setup, the import form): the panel's drop-down list.
- :class:`FilterSelect` — a long list on the Settings tab (the timezone,
  the workspace): type to filter it; the matches show in a box under the
  field, ↑ / ↓ move, Enter or a click picks, Esc puts the chosen one back.

Each holds a ``value`` and posts :class:`Picker.Changed` when the user
changes it (never when the program sets it).
"""
from __future__ import annotations

from typing import Any

from textual import events, on
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal
from textual.message import Message
from textual.widget import Widget
from textual.widgets import Input, OptionList, Select, Static
from textual.widgets.option_list import Option

from .theme import GREEN

CSS = f"""
Dropdown {{ height: 1; width: auto; }}
Dropdown > Select {{ width: auto; }}
Dropdown > Select > SelectCurrent {{ background: #262626; }}
Dropdown > Select:focus > SelectCurrent {{ background: #11463a; }}
FilterSelect {{ height: 1; width: 1fr; }}
FilterSelect > #fs-box {{ height: 1; width: 1fr; }}
FilterSelect > #fs-box > Input {{ width: 1fr; padding: 0 1; }}
FilterSelect > #fs-box > #fs-arrow {{ width: 3; height: 1; background: #262626; color: #9e9e9e;
                           content-align: center middle; }}
FilterSelect:focus-within > #fs-box > #fs-arrow {{ background: #11463a; color: {GREEN}; }}
FilterSelect > #fs-list {{
    display: none; overlay: screen; constrain: none inside; width: 1fr;
    height: auto; max-height: 12; border: none; background: #383838; padding: 0;
}}
FilterSelect.-open > #fs-list {{ display: block; }}
FilterSelect > #fs-list > .option-list--option {{ padding: 0 1; }}
FilterSelect > #fs-list > .option-list--option-highlighted,
FilterSelect > #fs-list:focus > .option-list--option-highlighted {{
    background: #11463a; color: {GREEN}; text-style: bold;
}}
"""

#: the drop-down's stand-in for None (Select keeps its own blank)
NONE = "__none__"


def same(a: Any, b: Any) -> bool:
    return a == b and type(a) is type(b)


#: a drop-down is as wide as its longest choice: this many columns at least
DROPDOWN_MIN = 12


def dropdown_width(options: list) -> int:
    """Columns for a drop-down of these ``(label, value)``: the longest label,
    a space and the arrow (``▼``) with a column either side."""
    longest = max((len(str(lbl)) for lbl, _v in options), default=0)
    return max(DROPDOWN_MIN, longest + 4)   # " label ▼ " and a column spare


def picker(options: list, value: Any = None, **kw) -> "Picker":
    """The field for these choices: a :class:`Dropdown`."""
    return Dropdown(options, value, **kw)


class Picker(Widget):
    """What the three share: ``options``, ``value``, :class:`Changed`."""

    class Changed(Message):
        def __init__(self, picker: "Picker", value: Any) -> None:
            super().__init__()
            self.picker, self.value = picker, value

        @property
        def control(self) -> "Picker":
            return self.picker

    def __init__(self, options: list, value: Any = None, **kw) -> None:
        super().__init__(**kw)
        self.options: list[tuple[str, Any]] = list(options)
        self._value = value

    @property
    def value(self) -> Any:
        return self._value

    @value.setter
    def value(self, v: Any) -> None:
        """Set by the program: no Changed."""
        self._value = v
        self._shown()

    def set_options(self, options: list, value: Any = None) -> None:
        self.options = list(options)
        self.value = value

    def index(self) -> int:
        return next((i for i, (_l, v) in enumerate(self.options) if same(v, self._value)), -1)

    def label(self) -> str:
        i = self.index()
        return self.options[i][0] if i >= 0 else ""

    def choose(self, v: Any) -> None:
        """Set by the user: Changed when it changed."""
        if same(v, self._value):
            return
        self._value = v
        self._shown()
        self.post_message(self.Changed(self, v))

    def _shown(self) -> None:
        self.refresh()


class Dropdown(Picker):
    """A drop-down list of ``(label, value)``; None may be a value.
    ``box_width`` (set before it is shown) overrides its own width."""

    box_width: "int | None" = None

    def compose(self) -> ComposeResult:
        sel = Select(self._opts(), value=self._cur(), allow_blank=self._cur() is Select.NULL,
                     compact=True, id="dd-select")
        sel.styles.width = self.box_width or dropdown_width(self.options)
        yield sel

    @property
    def select(self) -> Select:
        return self.query_one("#dd-select", Select)

    def _opts(self) -> list:
        return [(lbl, NONE if v is None else v) for lbl, v in self.options]

    def _cur(self):
        cur = NONE if self._value is None else self._value
        return cur if any(same(v, cur) for _l, v in self._opts()) else Select.NULL

    def focus(self, scroll_visible: bool = True):
        self.select.focus(scroll_visible)
        return self

    def _shown(self) -> None:
        try:
            sel = self.select
        except Exception:                                    # noqa: BLE001 (not mounted)
            return
        with sel.prevent(Select.Changed):
            if [(lbl, v) for lbl, v in sel._options if v is not Select.NULL] != self._opts():
                sel.set_options(self._opts())
                sel.styles.width = self.box_width or dropdown_width(self.options)
            cur = self._cur()
            if cur is Select.NULL:
                sel.clear()
            elif not same(sel.value, cur):
                sel.value = cur

    @on(Select.Changed, "#dd-select")
    def _picked(self, event: Select.Changed) -> None:
        event.stop()
        if event.value is Select.NULL:
            return
        self.choose(None if event.value == NONE else event.value)


class FilterSelect(Picker):
    """A drop-down whose text box filters the choices as it is typed: a
    click (on the box or its ▼) opens the whole list."""

    BINDINGS = [Binding("down", "move(1)", show=False),
                Binding("up", "move(-1)", show=False)]

    def __init__(self, options: list, value: Any = None, placeholder: str = "type to filter",
                 **kw) -> None:
        super().__init__(options, value, **kw)
        self.placeholder = placeholder
        self._matches: list[tuple[str, Any]] = []

    def compose(self) -> ComposeResult:
        with Horizontal(id="fs-box"):
            yield Input(self.label(), placeholder=self.placeholder, compact=True, id="fs-input")
            yield Static("▼", id="fs-arrow")
        yield OptionList(id="fs-list")

    def on_click(self, event: events.Click) -> None:
        """A click on the box or the ▼ opens the list (the ▼ closes it
        again); a click in the list is the list's own."""
        w = event.widget
        try:
            ol = self.query_one("#fs-list", OptionList)
        except Exception:                                    # noqa: BLE001 (not mounted)
            return
        if w is ol or (w is not None and ol in w.ancestors):
            return
        arrow = w is not None and w.id == "fs-arrow"
        if self.has_class("-open"):
            if arrow:
                self.close()
        else:
            self._filter("")
        self.input.focus()
        # its text selected: what is typed next replaces it (a filter)
        self.call_after_refresh(self._select_text)

    def _select_text(self) -> None:
        inp = self.input
        sel = getattr(inp, "select_all", None) or getattr(inp, "action_select_all", None)
        if sel is not None:
            sel()

    @property
    def input(self) -> Input:
        return self.query_one("#fs-input", Input)

    def focus(self, scroll_visible: bool = True):
        self.input.focus(scroll_visible)
        return self

    def _shown(self) -> None:
        try:
            inp = self.input
        except Exception:                                    # noqa: BLE001 (not mounted)
            return
        if inp.value != self.label():
            inp.value = self.label()

    # ── the list ─────────────────────────────────────────────────────────────
    def _filter(self, text: str) -> None:
        q = text.strip().lower()
        self._matches = [(lbl, v) for lbl, v in self.options
                         if not q or q in lbl.lower() or q in str(v).lower()]
        ol = self.query_one("#fs-list", OptionList)
        ol.clear_options()
        ol.add_options([Option(lbl) for lbl, _v in self._matches[:200]])
        if self._matches:
            cur = next((i for i, (_l, v) in enumerate(self._matches[:200])
                        if same(v, self._value)), 0)
            ol.highlighted = cur
        self.set_class(True, "-open")

    def close(self, keep_text: bool = False) -> None:
        self.set_class(False, "-open")
        if not keep_text:
            self._shown()

    @on(Input.Changed, "#fs-input")
    def _typed(self, event: Input.Changed) -> None:
        event.stop()
        # the chosen one's own label is the program showing it, not typing
        if event.value == self.label() and not self.has_class("-open"):
            return
        self._filter(event.value)

    @on(Input.Submitted, "#fs-input")
    def _enter(self, event: Input.Submitted) -> None:
        event.stop()
        if self.has_class("-open"):
            self._pick_highlighted()
        else:
            self._filter("")

    def action_move(self, d: int) -> None:
        if not self.has_class("-open"):
            self._filter("")
            return
        ol = self.query_one("#fs-list", OptionList)
        if ol.option_count:
            ol.highlighted = max(0, min(ol.option_count - 1, (ol.highlighted or 0) + d))

    def _pick_highlighted(self) -> None:
        ol = self.query_one("#fs-list", OptionList)
        i = ol.highlighted
        if i is None or not (0 <= i < len(self._matches)):
            return
        self.close(keep_text=True)
        self.choose(self._matches[i][1])
        self._shown()

    @on(OptionList.OptionSelected, "#fs-list")
    def _clicked(self, event: OptionList.OptionSelected) -> None:
        event.stop()
        self._pick_highlighted()
        self.input.focus()

    def on_key(self, event: events.Key) -> None:
        if event.key == "escape" and self.has_class("-open"):
            event.stop()
            event.prevent_default()
            self.close()

    def on_descendant_blur(self, event: events.DescendantBlur) -> None:
        # a click in the list moves the focus there for a moment: not a leave
        self.call_after_refresh(self._left)

    def _left(self) -> None:
        f = self.app.focused
        if f is None or (f is not self and self not in f.ancestors):
            self.close()
