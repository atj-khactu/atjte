"""The panel's questions, drawn ON the page under the top bar (no pop-up
window, no greyed page): yes / no with buttons, a line of text, and the
dropdown menu. (Settings are edited in place, :mod:`atjte.panel.settings_form`.)"""
from __future__ import annotations

from typing import Optional

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.widgets import Button, OptionList, Static

from .theme import AMBER, GREEN


class _Prompt(Vertical):
    """A question drawn ON the page, under the top bar (no pop-up window, no
    greyed page): shown with :func:`ask`, answered with :meth:`dismiss`,
    which removes it and calls back with the answer (None: Esc)."""

    BINDINGS = [Binding("escape", "close", "close", show=False)]

    def __init__(self) -> None:
        super().__init__()
        self._done = None
        self._back = None

    def dismiss(self, value=None) -> None:
        done, back = self._done, self._back
        self._done = None
        if self.is_attached:
            self.remove()
        if back is not None and back.is_attached:
            back.focus()
        if done is not None:
            done(value)

    def action_close(self) -> None:
        self.dismiss(None)


def ask(app, prompt: "_Prompt", done=None) -> "_Prompt":
    """Show *prompt* on the page now shown (one at a time); *done* gets the
    answer."""
    for old in app.screen.query(_Prompt):
        old.dismiss(None)
    prompt._done, prompt._back = done, app.focused
    app.screen.mount(prompt)
    return prompt


class ConfirmScreen(_Prompt):
    """A question with buttons ``[(id, label, danger)]``, on the page under
    the top bar; answered with the pressed button's id, or None (Esc)."""

    DEFAULT_CSS = f"""
    ConfirmScreen {{ position: absolute; overlay: screen; offset: 0 1; width: 100%;
                     height: auto; border: round {AMBER}; border-title-color: {AMBER};
                     background: #1a1a1a; padding: 0 1; }}
    ConfirmScreen #cf-row {{ height: auto; }}
    ConfirmScreen #cf-text {{ width: 1fr; height: auto; }}
    ConfirmScreen #cf-buttons {{ width: auto; height: 1; }}
    ConfirmScreen #cf-buttons Button {{ background: #11463a; color: {GREEN}; text-style: bold;
                          min-width: 10; margin: 0 0 0 1; }}
    ConfirmScreen #cf-buttons Button:focus {{ background: #00a37c; color: #1a1a1a; }}
    ConfirmScreen #cf-buttons Button.-danger {{ background: #6b1f1f; color: #ffd6d6; }}
    ConfirmScreen #cf-buttons Button.-danger:focus {{ background: #a33a3a; color: #ffffff; }}
    """

    def __init__(self, title: str, text: str, buttons: list) -> None:
        super().__init__()
        self.title_text, self.text, self.buttons = title, text, buttons
        self.border_title = title

    def compose(self) -> ComposeResult:
        with Horizontal(id="cf-row"):
            yield Static(Text(self.text), id="cf-text")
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


class TextScreen(_Prompt):
    """A question answered with one line of text (prefilled with *value*), on
    the page under the top bar; answered with the text (OK / Enter), or None
    (Cancel / Esc). *check* (text → why not, or None) keeps it open with the
    reason beside it."""

    DEFAULT_CSS = f"""
    TextScreen {{ position: absolute; overlay: screen; offset: 0 1; width: 100%;
                  height: auto; border: round {GREEN}; border-title-color: {GREEN};
                  background: #1a1a1a; padding: 0 1; }}
    TextScreen #tx-text {{ height: auto; color: #9e9e9e; }}
    TextScreen #tx-row {{ height: 1; margin: 1 0 0 0; }}
    TextScreen Input {{ width: 1fr; background: #262626; }}
    TextScreen Input:focus {{ background: #11463a; }}
    TextScreen #tx-msg {{ height: auto; }}
    TextScreen #tx-row Button {{ background: #11463a; color: {GREEN}; text-style: bold;
                          min-width: 10; margin: 0 0 0 1; }}
    TextScreen #tx-row Button:focus {{ background: #00a37c; color: #1a1a1a; }}
    """

    def __init__(self, title: str, text: str, value: str = "", ok: str = "OK",
                 check=None) -> None:
        super().__init__()
        self.title_text, self.text, self.value, self.ok, self.check = (
            title, text, value, ok, check)
        self.border_title = title

    def compose(self) -> ComposeResult:
        from textual.widgets import Input
        yield Static(Text(self.text), id="tx-text")
        with Horizontal(id="tx-row"):
            yield Input(self.value, id="tx-input", compact=True)
            yield Button(self.ok, id="tx-ok", compact=True)
            yield Button("Cancel", id="tx-cancel", compact=True)
        yield Static(id="tx-msg")

    def on_mount(self) -> None:
        self.query_one("#tx-input").focus()

    def _ok(self) -> None:
        value = self.query_one("#tx-input").value.strip()
        why = self.check(value) if self.check else None
        if why:
            self.query_one("#tx-msg", Static).update(Text(f"✗ {why}", style="#ff6b6b"))
            return
        self.dismiss(value)

    def on_input_submitted(self, event) -> None:
        event.stop()
        self._ok()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        if event.button.id == "tx-ok":
            self._ok()
        else:
            self.dismiss(None)
