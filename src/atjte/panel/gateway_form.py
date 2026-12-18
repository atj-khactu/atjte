"""The Gateways tab's settings, edited IN PLACE on the detail pane. New
gateway adds a DRAFT row to the list: its form here (:meth:`GatewayForm.
load_new`) picks the kind and name and fills in the settings, and Save
changes creates the gateway (Discard drops the row).

Every field is the gateway's as :func:`gateway_ctl.current` reads it; a
change is kept UNSAVED (amber, counted beside Save changes) until Save
changes writes them all through :func:`gateway_ctl.save`, which checks them
as the gateway itself would. A secret is never shown: its box says whether
one is saved, and left blank keeps it. A running gateway reads its settings
at start, so a save tells the user to restart it.
"""
from __future__ import annotations

from typing import Optional

from rich.text import Text
from textual import on
from textual.app import ComposeResult
from textual.message import Message
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.widgets import Button, Input, Static

from . import data, gateway_ctl as ctl
from .pickers import DROPDOWN_MIN, Dropdown, Picker, dropdown_width
from .theme import AMBER, DIM, GREEN, RED

#: a box is at most this wide (a longer value scrolls in it)
FIELD_MAX = 48
#: a secret's box: wide enough for its placeholder
SECRET_W = 26
#: what a SAVED secret's empty box shows (as the password dots do)
SAVED_MASK = "\u2022" * 16

CSS = f"""
GatewayForm {{ height: auto; }}
#gf-head {{ height: 1; margin: 1 0 0 0; color: {GREEN}; text-style: bold; }}
#gf-rows {{ height: auto; max-height: 34; }}
/* a thin rule between rows: a row's own line + its separator line */
.gf-row {{ height: 2; border-bottom: solid #333333; }}
.gf-row:last-of-type {{ height: 1; border-bottom: none; }}
.gf-name {{ width: 26; }}
.gf-name.-pending {{ color: {AMBER}; text-style: bold; }}
.gf-fixed {{ width: auto; color: {DIM}; padding: 0 1; }}
.gf-row Input {{ width: auto; background: #262626; padding: 0 1; }}
.gf-row Input:focus {{ background: #11463a; }}
.gf-row Input.-pending {{ color: {AMBER}; text-style: bold; }}
.gf-row Input.-saved > .input--placeholder {{ color: #c8c8c8; }}
#gf-bar {{ margin: 1 0 0 0; }}
#gf-changes {{ width: 1fr; }}
#gf-msg {{ height: auto; }}
"""


def new_draft(kind: str = "mt5") -> dict:
    """A New gateway row's draft: its kind, name and the values typed."""
    return {"kind": kind, "name": "", "values": {}}


class GatewayForm(Vertical):
    class Created(Message):
        """The draft was created: the gateway folder *folder*."""
        def __init__(self, folder, text: str) -> None:
            super().__init__()
            self.folder, self.text = folder, text

    class Dropped(Message):
        """Discard on the draft: its row goes."""

    def __init__(self, **kw) -> None:
        super().__init__(**kw)
        self.ws = None
        self.g: Optional[data.Gateway] = None
        #: the New gateway row's draft while it is shown (``new_draft``)
        self.draft: Optional[dict] = None
        self._base: dict = {}
        self.pending: dict = {}

    def compose(self) -> ComposeResult:
        yield Static("SETTINGS", id="gf-head")
        yield VerticalScroll(id="gf-rows")
        with Horizontal(id="gf-bar", classes="ctl"):
            yield Static(id="gf-changes")
            yield Button("Save changes", id="gf-save", compact=True)
            yield Button("Discard", id="gf-discard", compact=True)
        yield Static(id="gf-msg")

    # ── loading ──────────────────────────────────────────────────────────────
    def load(self, ws, g: Optional[data.Gateway], force: bool = False) -> None:
        """Show *g*'s settings; the same gateway again keeps what is typed."""
        if not force and g is not None and self.g is not None and g.dir == self.g.dir:
            return
        self.ws, self.g, self.pending, self.draft = ws, g, {}, None
        self.query_one("#gf-head", Static).update("SETTINGS")
        self.query_one("#gf-save", Button).label = "Save changes"
        rows = self.query_one("#gf-rows", VerticalScroll)
        rows.remove_children()
        self.query_one("#gf-msg", Static).update("")
        if g is None:
            self.display = False
            return
        self.display = True
        if g.remote is not None:
            rows.mount(Static(Text(f"A remote gateway: set it up on its gateway host's page, "
                                   f"http://{g.remote['host']}:{g.remote['status_port']}/ "
                                   f"(over Tailscale).", style=DIM)))
            self._bar()
            return
        if g.kind not in ctl.KINDS:
            rows.mount(Static(Text(f"The panel does not edit {g.kind} gateways: edit its "
                                   f"{ctl.CONFIG} / {ctl.ENV} by hand.", style=DIM)))
            self._bar()
            return
        values = ctl.current(g)
        k = ctl.KINDS[g.kind]
        out, boxes = [], []

        def row(key, label, widget):
            name = Static(label, classes="gf-name", id=f"gf-n-{key}")
            out.append(Horizontal(name, widget, classes="gf-row"))
            if isinstance(widget, (Input, Dropdown)):
                boxes.append(widget)

        port = values.get("listen_port")
        row("listen_port", "Port", self._input("listen_port", "" if port is None else str(port)))
        for f in k.fields:
            if not ctl.shows(g.kind, f.key, str(values.get("exchange") or "")):
                continue
            if f.create_only:
                row(f.key, f.label, Static(str(values.get(f.key) or "—"), classes="gf-fixed"))
                continue
            wid = f"gf-f-{f.key}"
            if f.kind == "select":
                opts = [(str(o), o) for o in ctl.options(f)]
                cur = values.get(f.key) or f.default
                w = Dropdown(opts, cur if any(v == cur for _l, v in opts) else None, id=wid)
                w.width_needed = dropdown_width(opts)
            elif f.kind == "secret":
                saved = (values.get("_set") or {}).get(f.key)
                # a saved secret shows as dots, never as its value: the box
                # stays EMPTY (nothing to select or copy; blank keeps it)
                w = Input(password=True, id=wid, compact=True,
                          placeholder=SAVED_MASK if saved else "")
                w.set_class(bool(saved), "-saved")
                w.width_needed = SECRET_W
            else:
                v = values.get(f.key, "")
                if isinstance(v, (list, tuple)):
                    v = ", ".join(map(str, v))
                w = self._input(f.key, "" if v is None else str(v))
            row(f.key, f.label + (" *" if ctl.required(g.kind, f, str(values.get("exchange")
                                                                     or "")) else ""), w)
        self._fit_boxes(boxes)
        rows.mount_all(out)
        self.call_after_refresh(self._baseline)

    @staticmethod
    def _fit_boxes(boxes: list) -> None:
        width = max(DROPDOWN_MIN, min(FIELD_MAX, max(
            (getattr(b, "width_needed", 0) for b in boxes), default=0)))
        for b in boxes:
            if isinstance(b, Dropdown):
                b.box_width = width
            b.styles.width = width

    # ── the New gateway row ──────────────────────────────────────────────────
    def load_new(self, ws, draft: dict, force: bool = False) -> None:
        """The draft's form: Kind, Name, the port and every setting of that
        kind (those fixed after creation too), as typed so far."""
        if not force and self.draft is draft:
            return
        self.ws, self.g, self.draft, self.pending = ws, None, draft, {}
        self.display = True
        self.query_one("#gf-head", Static).update("NEW GATEWAY")
        self.query_one("#gf-save", Button).label = "Create"
        rows = self.query_one("#gf-rows", VerticalScroll)
        rows.remove_children()
        self.query_one("#gf-msg", Static).update("")
        kind = draft["kind"]
        k = ctl.KINDS[kind]
        vals = draft["values"]
        out, boxes = [], []

        def row(key, label, widget):
            out.append(Horizontal(Static(label, classes="gf-name", id=f"gf-n-{key}"),
                                  widget, classes="gf-row"))
            boxes.append(widget)

        kinds = [(kk.label, kk.id) for kk in ctl.KINDS.values()]
        w = Dropdown(kinds, kind, id="gf-kind")
        w.width_needed = dropdown_width(kinds)
        row("kind", "Connector", w)
        w = Input(draft["name"], id="gf-name", compact=True)
        w.width_needed = 34
        row("name", "Name *", w)
        # the next port free in EVERY listed workspace (one port, one gateway)
        port = vals.get("listen_port") or str(ctl.suggest_port(ws, kind))
        row("listen_port", "Port", self._input("listen_port", str(port)))
        exchange = str(vals.get("exchange") or next(
            (f.default for f in k.fields if f.key == "exchange"), "") or "")
        for f in k.fields:
            if not ctl.shows(kind, f.key, exchange):
                continue
            wid = f"gf-f-{f.key}"
            if f.kind == "select":
                opts = [(str(o), o) for o in ctl.options(f)]
                cur = vals.get(f.key, f.default)
                w = Dropdown(opts, cur if any(v == cur for _l, v in opts) else None, id=wid)
                w.width_needed = dropdown_width(opts)
            elif f.kind == "secret":
                w = Input(vals.get(f.key, ""), password=True, id=wid, compact=True)
                w.width_needed = SECRET_W
            else:
                v = vals.get(f.key, f.default)
                if isinstance(v, (list, tuple)):
                    v = ", ".join(map(str, v))
                w = self._input(f.key, "" if v is None else str(v))
            row(f.key, f.label + (" *" if ctl.required(kind, f, exchange) else ""), w)
        self._fit_boxes(boxes)
        rows.mount_all(out)
        self._bar()

    def _draft_changed(self, w) -> None:
        d = self.draft
        if w.id == "gf-kind":
            if w.value and w.value != d["kind"]:
                d["kind"], d["values"] = str(w.value), {}
                self.call_later(self._rekind)
            return
        if w.id == "gf-name":
            d["name"] = w.value
        elif (w.id or "").startswith("gf-f-"):
            key = w.id[5:]
            was = str(d["values"].get(key) or "")
            d["values"][key] = w.value
            # the exchange decides which rows show (OKX's Region, a key pair
            # venue's missing secret): redraw when they change
            if key == "exchange" and (ctl.shown_fields(d["kind"], was or "kraken")
                                      != ctl.shown_fields(d["kind"], str(w.value or ""))):
                self.call_later(self._redraw_draft)

    def _redraw_draft(self) -> None:
        for w in self.query("#gf-rows Input, #gf-rows Picker"):   # keep what was typed
            if (w.id or "").startswith("gf-f-"):
                self.draft["values"][w.id[5:]] = w.value
        self.load_new(self.ws, self.draft, force=True)
        self.call_after_refresh(lambda: self.query_one("#gf-f-exchange").focus())

    def _rekind(self) -> None:
        self.load_new(self.ws, self.draft, force=True)
        self.call_after_refresh(lambda: self.query_one("#gf-kind").focus())

    def create(self) -> bool:
        """The draft through :func:`gateway_ctl.save` (``create``); False (and
        why, under it) when refused, nothing written."""
        d = self.draft
        try:
            folder, written = ctl.save(self.ws, d["kind"], d["name"].strip(), self.values(),
                                       create=True)
        except ctl.SetupError as e:
            self.message(f"✗ {e}", RED)
            return False
        except Exception as e:                               # noqa: BLE001
            self.message(f"✗ {type(e).__name__}: {e}", RED)
            return False
        self.post_message(self.Created(folder, f"Created {folder.name}: " + ", ".join(written)))
        return True

    @staticmethod
    def _input(key: str, text: str) -> Input:
        w = Input(text, id=f"gf-f-{key}", compact=True)
        w.width_needed = len(text) + 4
        return w

    def _baseline(self) -> None:
        self._base = self.values()
        self.pending = {}
        self._bar()

    def values(self) -> dict:
        out = {}
        for w in self.query("#gf-rows Input, #gf-rows Picker"):
            if (w.id or "").startswith("gf-f-"):
                out[w.id[5:]] = w.value
        return out

    # ── changes ──────────────────────────────────────────────────────────────
    @on(Input.Changed)
    @on(Picker.Changed)
    def _changed(self, event) -> None:
        event.stop()
        w = event.control
        if self.draft is not None:
            self._draft_changed(w)
            return
        key = (w.id or "")[5:]
        if not (w.id or "").startswith("gf-f-") or key not in self._base:
            return
        if w.value != self._base[key]:
            self.pending[key] = w.value
        else:
            self.pending.pop(key, None)
        on_ = key in self.pending
        w.set_class(on_, "-pending")
        for n in self.query(f"#gf-n-{key}"):
            n.set_class(on_, "-pending")
        self._bar()

    def _bar(self) -> None:
        if self.draft is not None:
            self.query_one("#gf-changes", Static).update(Text(
                "not created yet",
                style=f"bold {AMBER}"))
            self.query_one("#gf-save", Button).disabled = False
            self.query_one("#gf-discard", Button).disabled = False
            return
        n = len(self.pending)
        self.query_one("#gf-changes", Static).update(
            Text(f"{n} unsaved change{'s' if n != 1 else ''}", style=f"bold {AMBER}") if n
            else Text("no unsaved changes", style=DIM))
        self.query_one("#gf-save", Button).disabled = not n
        self.query_one("#gf-discard", Button).disabled = not n

    def message(self, text: str, style: str = DIM) -> None:
        self.query_one("#gf-msg", Static).update(Text(text, style=style) if text else "")

    def save(self) -> bool:
        """Every field through :func:`gateway_ctl.save`; False (and why, in
        the line under it) when refused."""
        if self.draft is not None:
            return self.create()
        g = self.g
        if g is None or not self.pending:
            return True
        try:
            folder, written = ctl.save(self.ws, g.kind, g.dir.name, self.values(), create=False)
        except ctl.SetupError as e:
            self.message(f"✗ {e}", RED)
            return False
        except Exception as e:                               # noqa: BLE001
            self.message(f"✗ {type(e).__name__}: {e}", RED)
            return False
        self.load(self.ws, g, force=True)
        self.message(f"Saved {folder.name}: " + ", ".join(written)
                     + (". It is running: stop and start it to use them." if g.running else "."),
                     GREEN)
        return True

    def discard(self) -> None:
        if self.draft is not None:
            self.post_message(self.Dropped())
            return
        self.load(self.ws, self.g, force=True)

    @on(Button.Pressed, "#gf-save")
    def _save_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        self.save()

    @on(Button.Pressed, "#gf-discard")
    def _discard_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        self.discard()

    @on(Input.Submitted)
    def _submitted(self, event: Input.Submitted) -> None:
        event.stop()
        event.input.screen.focus_next()

