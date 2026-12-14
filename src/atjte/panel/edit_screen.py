"""The panel's yes / no dialog: a question and its buttons. (Settings are
edited in place, :mod:`atjte.panel.settings_form`.)"""
from __future__ import annotations

from typing import Optional

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen
from textual.widgets import Button, OptionList, Static

from .theme import AMBER, GREEN


class ConfirmScreen(ModalScreen[Optional[str]]):
    """A question with buttons ``[(id, label, danger)]``; dismissed with the
    pressed button's id, or None (Esc)."""

    DEFAULT_CSS = f"""
    ConfirmScreen {{ align: center middle; background: #000000 60%; }}
    #cf-box {{ width: 72; max-width: 95%; height: auto; border: round {AMBER};
               background: #1a1a1a; padding: 1 2; }}
    #cf-text {{ height: auto; }}
    #cf-buttons {{ height: 1; margin: 1 0 0 0; }}
    #cf-buttons Button {{ background: #11463a; color: {GREEN}; text-style: bold;
                          min-width: 10; margin: 0 1 0 0; }}
    #cf-buttons Button:focus {{ background: #00a37c; color: #1a1a1a; }}
    #cf-buttons Button.-danger {{ background: #6b1f1f; color: #ffd6d6; }}
    #cf-buttons Button.-danger:focus {{ background: #a33a3a; color: #ffffff; }}
    """
    BINDINGS = [Binding("escape", "close", "close", show=False)]

    def __init__(self, title: str, text: str, buttons: list) -> None:
        super().__init__()
        self.title_text, self.text, self.buttons = title, text, buttons

    def compose(self) -> ComposeResult:
        t = Text(self.title_text + "\n", style=f"bold {AMBER}")
        t.append(self.text)
        with Vertical(id="cf-box"):
            yield Static(t, id="cf-text")
            with Horizontal(id="cf-buttons"):
                for bid, label, danger in self.buttons:
                    yield Button(label, id=f"cf-{bid}", compact=True,
                                 classes="-danger" if danger else "")

    def on_mount(self) -> None:
        # the first harmless button has the focus: a stray Enter does no harm
        safe = next((b for b, _l, d in self.buttons if not d), self.buttons[0][0])
        self.query_one(f"#cf-{safe}", Button).focus()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        self.dismiss((event.button.id or "")[3:])

    def action_close(self) -> None:
        self.dismiss(None)


class PopupMenu(OptionList):
    """A dropdown / right-click menu drawn ON the page (not a screen of its
    own: a screen over the page hid it, 2026-12-11): ``[(id, label)]`` at
    screen cell *at*; *done* gets the picked id, or None (Esc, or focus
    gone — a click anywhere else). An item whose id is None is a line that
    cannot be picked (a question over its answers); a label may be a Rich
    Text. *highlight* = the id highlighted first (else the first item that
    can be picked). Mount it on the screen: :func:`open_menu`."""

    DEFAULT_CSS = f"""
    PopupMenu {{ position: absolute; overlay: screen; constrain: none none;
                 width: auto; min-width: 18; height: auto; border: round {GREEN};
                 background: #1a1a1a; padding: 0; }}
    /* "tall": thin lines, the top / bottom one on the cell's OUTER edge (a
       round border's line runs through the middle of its cells, so the
       menu's background showed as a dark band beyond it); beside the side
       lines it is the page's own background (#1a1a1a, the screen's) */
    PopupMenu, PopupMenu:focus {{ border: tall {GREEN}; background-tint: #00000000; }}
    PopupMenu > .option-list--option-highlighted,
    PopupMenu:focus > .option-list--option-highlighted {{
        background: #11463a; color: {GREEN}; text-style: bold; }}
    """
    BINDINGS = [Binding("escape", "close", "close", show=False)]

    def __init__(self, items: list, at: tuple[int, int], done,
                 highlight: Optional[str] = None) -> None:
        from textual.widgets.option_list import Option
        super().__init__(*[Option(label, id=i, disabled=i is None) for i, label in items])
        # names of its own: Textual's widgets use _closed etc. themselves
        # (setting _closed broke the widget's message pump: the app hung)
        self._menu_items, self._menu_at, self._menu_done = items, at, done
        self._menu_highlight = highlight
        self._menu_over = False

    def on_mount(self) -> None:
        w = max(Text(label).cell_len if isinstance(label, str) else label.cell_len
                for _i, label in self._menu_items) + 6
        h = len(self._menu_items) + 2
        size = self.screen.size
        self.styles.offset = (max(0, min(self._menu_at[0], size.width - w)),
                              max(0, min(self._menu_at[1], size.height - h)))
        ids = [i for i, _label in self._menu_items]
        self.highlighted = (ids.index(self._menu_highlight) if self._menu_highlight in ids
                            else next(n for n, i in enumerate(ids) if i is not None))
        self.focus()

    def close(self, picked: Optional[str]) -> None:
        if self._menu_over:
            return
        self._menu_over = True
        self.remove()
        # after the key / click that picked it is handled: a dialog the pick
        # opens must not receive that same Enter
        self.app.call_later(self._menu_done, picked)

    def on_option_list_option_selected(self, event) -> None:
        event.stop()
        self.close(event.option.id)

    def on_blur(self, _event) -> None:
        self.close(None)

    def action_close(self) -> None:
        self.close(None)


def open_menu(screen, items: list, at: tuple[int, int], done,
              highlight: Optional[str] = None) -> PopupMenu:
    """Show a :class:`PopupMenu` on *screen* (one at a time)."""
    for old in screen.query(PopupMenu):
        old.close(None)
    menu = PopupMenu(items, at, done, highlight)
    screen.mount(menu)
    return menu


class TextScreen(ModalScreen[Optional[str]]):
    """A question answered with one line of text (prefilled with *value*);
    dismissed with the text (OK / Enter), or None (Cancel / Esc). *check*
    (text → why not, or None) keeps it open with the reason under it."""

    DEFAULT_CSS = f"""
    TextScreen {{ align: center middle; background: #000000 60%; }}
    #tx-box {{ width: 72; max-width: 95%; height: auto; border: round {GREEN};
               background: #1a1a1a; padding: 1 2; }}
    #tx-text {{ height: auto; margin: 0 0 1 0; }}
    #tx-box Input {{ background: #262626; }}
    #tx-box Input:focus {{ background: #11463a; }}
    #tx-msg {{ height: auto; }}
    #tx-buttons {{ height: 1; margin: 1 0 0 0; }}
    #tx-buttons Button {{ background: #11463a; color: {GREEN}; text-style: bold;
                          min-width: 10; margin: 0 1 0 0; }}
    #tx-buttons Button:focus {{ background: #00a37c; color: #1a1a1a; }}
    """
    BINDINGS = [Binding("escape", "close", "close", show=False)]

    def __init__(self, title: str, text: str, value: str = "", ok: str = "OK",
                 check=None) -> None:
        super().__init__()
        self.title_text, self.text, self.value, self.ok, self.check = (
            title, text, value, ok, check)

    def compose(self) -> ComposeResult:
        from textual.widgets import Input
        t = Text(self.title_text + "\n", style=f"bold {GREEN}")
        t.append(self.text)
        with Vertical(id="tx-box"):
            yield Static(t, id="tx-text")
            yield Input(self.value, id="tx-input", compact=True)
            yield Static(id="tx-msg")
            with Horizontal(id="tx-buttons"):
                yield Button(self.ok, id="tx-ok", compact=True)
                yield Button("Cancel", id="tx-cancel", compact=True)

    def on_mount(self) -> None:
        self.query_one("#tx-input").focus()

    def _done(self) -> None:
        value = self.query_one("#tx-input").value.strip()
        why = self.check(value) if self.check else None
        if why:
            self.query_one("#tx-msg", Static).update(Text(f"✗ {why}", style="#ff6b6b"))
            return
        self.dismiss(value)

    def on_input_submitted(self, event) -> None:
        event.stop()
        self._done()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        if event.button.id == "tx-ok":
            self._done()
        else:
            self.dismiss(None)

    def action_close(self) -> None:
        self.dismiss(None)
