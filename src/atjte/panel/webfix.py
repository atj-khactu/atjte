"""Fixes for the apps served in a browser tab (textual-serve's web driver).

**A lone Escape.** Textual reads ESC as the start of an escape sequence and
only calls it the Escape key once ``ESCAPE_DELAY`` has passed with nothing
after it — a check its web driver makes only after the NEXT read from the
browser. On Windows that read blocks (``_input_reader_windows`` ignores its
timeout), so Escape waited for the next mouse move or key: a menu did not
close on Esc (2026-12-11). The browser's terminal (xterm.js) sends every
escape sequence in ONE packet, so a packet holding only ESC, with the parser
not inside a sequence, IS the Escape key: it is answered at once."""

from __future__ import annotations

_done = False


def patch_lone_escape() -> None:
    """Teach the web driver's parser that a lone ESC packet = Escape (once,
    process-wide; the terminal driver is untouched: only the web driver is
    fed packet by packet)."""
    global _done
    if _done:
        return
    from textual import events
    from textual._xterm_parser import XTermParser

    feed = XTermParser.feed

    def feed_lone_escape(self, data: str):
        if data == "\x1b" and not self._tokens and self._timeout_time is None:
            return iter((events.Key("escape", "\x1b"),))
        return feed(self, data)

    XTermParser.feed = feed_lone_escape
    _done = True
