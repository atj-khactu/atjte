"""The input settings of a strategy, edited IN PLACE (Main → Settings tab).

One row per setting: its name, then its value in a text box — a dropdown
for True / False and choices; a setting that cannot be edited here (the
market, the type, a secret) is plain text. What is typed is read and
checked as it is typed (:func:`atjte.panel.edit.parse` / ``problem``):

- a valid value that differs from the saved one is an UNSAVED change
  (amber), reported with :class:`SettingsForm.Changed`; typing the saved
  value back takes it away again;
- a value that is refused is red (the reason in :attr:`invalid`, shown by
  the app under the rows) and is never an unsaved change (Save refuses
  while one is shown);
- Esc in a box puts the saved value back.

The market is two rows: GATEWAY (a drop-down of every gateway the strategy
can trade through) and SYMBOL — a type-to-filter list of that gateway's
markets (a text box where the gateway publishes no list, nothing before a
gateway is picked). A new gateway, even unsaved, swaps SYMBOL's list at
once: the symbol is kept where the new gateway carries it, else cleared.

Nothing is written here: the app saves the unsaved changes
(:func:`atjte.panel.edit.save`).
"""
from __future__ import annotations

from typing import Any, Optional

from textual import events, on
from textual.css.query import NoMatches
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.message import Message
from textual.widgets import Button, Input, Select, Static

from . import data, edit
from .pickers import DROPDOWN_MIN, FilterSelect, Picker, dropdown_width
from .theme import AMBER, DIM, GREEN, RED

#: the drop-down's stand-in for None (Select has its own blank)
NONE = "__none__"

CSS = f"""
SettingsForm {{ height: 1fr; }}
#sf-rows {{ height: 1fr; }}
.sf-head {{ height: 1; margin: 1 0 0 0; color: {GREEN}; text-style: bold; }}
/* a thin rule between rows, as on the gateway form */
.sf-row {{ height: 2; border-bottom: solid #333333; }}
.sf-name {{ width: 26; }}
.sf-name.-pending {{ color: {AMBER}; text-style: bold; }}
.sf-name.-invalid {{ color: {RED}; text-style: bold; }}
.sf-fixed {{ width: 1fr; color: {DIM}; }}
.sf-row Input {{ width: auto; background: #262626; padding: 0 1; }}
.sf-row Input:focus {{ background: #11463a; }}
.sf-row Input.-default {{ color: {DIM}; }}
.sf-row Input.-pending {{ color: {AMBER}; text-style: bold; }}
.sf-row Input.-invalid {{ background: #4a1f1f; color: #ffd6d6; }}
.sf-row Select {{ width: auto; }}
.sf-row Select > SelectCurrent {{ background: #262626; }}
.sf-row Select:focus > SelectCurrent {{ background: #11463a; }}
.sf-row Select.-pending > SelectCurrent {{ color: {AMBER}; text-style: bold; }}
.sf-row FilterSelect Input {{ background: #262626; }}
.sf-row FilterSelect Input:focus {{ background: #11463a; }}
.sf-row FilterSelect.-pending > Input {{ color: {AMBER}; text-style: bold; }}
.sf-row FilterSelect.-invalid > Input {{ background: #4a1f1f; color: #ffd6d6; }}
.sf-row .sf-hint {{ width: 1fr; color: {AMBER}; }}
.sf-row .sf-usd {{ width: 1fr; color: #9e9e9e; padding: 0 0 0 2; }}
.sf-delete {{ margin: 2 0 1 0; }}
.sf-confirm {{ height: auto; margin: 0 0 1 0; }}
.sf-confirm .sf-ask {{ width: 1fr; color: {RED}; text-style: bold; }}
.sf-confirm Button {{ margin: 0 0 0 1; }}
.sf-confirm Button.-danger {{ background: #6b1f1f; color: #ffd6d6; }}
.sf-confirm Button.-danger:focus {{ background: #a33a3a; color: #ffffff; }}
.sf-delete .sf-hint {{ color: #6f6f6f; }}

"""


def usd_note(name: str, value: Any, price: Optional[float], unit: str,
             order_units: Optional[float] = None) -> Optional[str]:
    """The rough USD figure shown after a setting's box, by its name: bps of
    the price (``*_BPS``: per one unit, and per order for a spread), a
    skew per unit held (``*_BPS_PER_UNIT``), or a size (``*_UNITS``).
    None for any other setting, or no price; ``—`` for a value that is not
    a number."""
    n = name.upper()
    kind = ("skew" if n.endswith("_BPS_PER_UNIT") else "bps" if n.endswith("_BPS")
            else "units" if n.endswith("_UNITS") else None)
    if kind is None or not price or value is None or str(value).strip() in ("", "None"):
        return None
    try:
        v = float(value)
    except (TypeError, ValueError):
        return "≈ —"
    unit = unit or "unit"
    if kind == "units":
        return f"≈ ${money(v * price)}"
    usd = v / 1e4 * price
    if kind == "skew":
        return f"≈ ${money(usd)} off the fair value per {unit} held"
    out = f"≈ ${money(usd)} per {unit}"
    if ("SPREAD" in n or n in ("ENTRY_BPS", "EXIT_BPS")) and order_units:
        out += f" · ${money(usd * order_units)} per {order_units:g} {unit} order"
    return out


def money(v: float) -> str:
    """A rough dollar figure: 24,012 · 24.01 · 0.024 (− for a negative)."""
    a = abs(v)
    s = f"{a:,.0f}" if a >= 1000 else f"{a:,.2f}" if a >= 1 else f"{a:.3g}"
    return ("−" if v < 0 else "") + s


#: the setting whose value sizes an order (the spread's per-order figure)
ORDER_SIZE = "ORDER_SIZE_UNITS"

#: a form's boxes: at most this wide (a longer value scrolls in its box)
FIELD_MAX = 40


def field_width(editors: list) -> int:
    """One width for every box of a form: the widest one's need, between
    :data:`~atjte.panel.pickers.DROPDOWN_MIN` and :data:`FIELD_MAX`."""
    need = [getattr(e, "width_needed", 0) for e in editors]
    return max(DROPDOWN_MIN, min(FIELD_MAX, max(need, default=0)))


def choices(st: data.Setting) -> Optional[list[tuple[str, Any]]]:
    """The choices (a drop-down), or None for a text box."""
    spec = st.spec
    if spec is None:
        return [("True", True), ("False", False)] if st.kind == "live" else None
    if spec.type == "boolean":
        return [("True", True), ("False", False)] + ([("None", None)] if spec.optional else [])
    if spec.type == "choice":
        opts = [(c if isinstance(c, str) else repr(c), c) for c in spec.choices]
        return opts + ([("None", None)] if spec.optional else [])
    return None


def same(a: Any, b: Any) -> bool:
    return a == b and type(a) is type(b)


class SettingsForm(Vertical):
    class Changed(Message):
        """A row's value is (or is no longer) an unsaved change: *value* is
        the new value, or *cleared* when it is the saved one again."""

        def __init__(self, row_key: str, setting: data.Setting, value: Any,
                     cleared: bool) -> None:
            super().__init__()
            self.row_key, self.setting, self.value, self.cleared = (
                row_key, setting, value, cleared)

    class SaveAsked(Message):
        """Enter in a row that applies at once (the NAME): save it now."""

        def __init__(self, row_key: str) -> None:
            super().__init__()
            self.row_key = row_key

    def __init__(self, **kw) -> None:
        super().__init__(**kw)
        self.settings: dict[str, data.Setting] = {}
        self.invalid: dict[str, str] = {}
        self.strategy: Optional[data.Strategy] = None
        self._signature: Optional[tuple] = None
        self._loading = False
        #: the gateway the form shows (GATEWAY's unsaved value, else saved)
        self._gw: Optional[str] = None
        #: SYMBOL's row key and the value it shows now
        self._sym_rk: Optional[str] = None
        self._sym_value: Optional[str] = None
        self._width = DROPDOWN_MIN
        #: (price of one unit, where from) for the rough USD figures
        self.price: Optional[tuple] = None

    def compose(self) -> ComposeResult:
        yield VerticalScroll(id="sf-rows")

    # ── building ─────────────────────────────────────────────────────────────
    @staticmethod
    def _wid(row_key: str) -> str:
        return "sf-" + "".join(c if c.isalnum() else "_" for c in row_key)

    # ── finding a row's widgets ──────────────────────────────────────────────
    # The form looks its boxes up by id on every refresh (each setting, its
    # USD note). A query walks the DOM: about half a second for a strategy's
    # ~40 settings, every 2 s. The widgets the form BUILT are kept here by id
    # instead — the current rows exactly (while a rebuild runs, the old rows,
    # still being removed, carry the same ids: a DOM walk could find those).
    def _find(self, wid: str) -> list:
        w = (self.__dict__.get("_wmap") or {}).get(wid)
        return [w] if w is not None else []

    def clear(self) -> None:
        self._wmap = {}
        self._signature = None
        self.settings, self.invalid, self.strategy = {}, {}, None
        self.query_one("#sf-rows").remove_children()

    def load(self, s: data.Strategy, sections: list, pending: dict, force: bool = False,
             price: Optional[tuple] = None) -> None:
        """Show *s*'s settings. The rows are built again only for another
        strategy, another set of settings, or *force*; otherwise a box the
        user is not editing takes the saved value as the files say now."""
        self.price = tuple(price) if price else None
        sig = (s.key, tuple((cat, x.name) for cat, items in sections for x in items))
        fresh = {f"{cat}:{x.name}": x for cat, items in sections for x in items}
        if force or sig != self._signature:
            self._build(s, sections, pending, sig)
            return
        self.settings = fresh
        self.strategy = s
        focused = self.app.focused
        for rk, st in fresh.items():
            if rk in pending or rk in self.invalid or st.kind == "symbol":
                continue
            for w in self._find(self._wid(rk)):
                if w is focused or w.has_focus_within:
                    continue
                self._set_widget(w, st)
        self._usd_notes()

    def _build(self, s, sections, pending, sig) -> None:
        self._signature = sig
        self.strategy = s
        self.invalid = {}
        self.settings = {f"{cat}:{x.name}": x for cat, items in sections for x in items}
        self._gw, self._sym_rk, self._sym_value = None, None, None
        for rk, st in self.settings.items():
            if st.kind == "gateway":
                self._gw = pending[rk][1] if rk in pending else st.value
            elif st.kind == "symbol":
                self._sym_rk = rk
                self._sym_value = pending[rk][1] if rk in pending else st.value
        rows, editors, made = [], [], {}
        for cat, items in sections:
            if not items:
                continue
            rows.append(Static(cat.upper(), classes="sf-head"))
            for st in items:
                rk = f"{cat}:{st.name}"
                name = Static(st.name, classes="sf-name", id=self._wid(rk) + "-name")
                ed = self._editor(rk, st, pending.get(rk))
                editors.append(ed)
                row = [name, ed]
                if usd_note(st.name, 1, 1.0, "") is not None and st.editable:
                    row.append(Static("", classes="sf-usd", id=self._wid(rk) + "-usd"))
                made.update({w.id: w for w in row if w.id})
                box = Horizontal(*row, classes="sf-row", id=self._wid(rk) + "-row")
                made[box.id] = box
                rows.append(box)
        # every box of the form one width: what its widest value needs
        width = self._width = field_width(editors)
        for ed in editors:
            if isinstance(ed, (Input, Select, FilterSelect)):
                ed.styles.width = width
        # last, at the bottom of the page: delete the strategy (to archive/)
        delete = Button("Delete strategy", id="bot-delete", compact=True, classes="-danger")
        delete.disabled = getattr(self.app, "_delete_disabled", True)
        rows.append(Horizontal(Static("moved to archive/, nothing erased; its bot must be "
                                      "stopped", classes="ctl-spacer sf-hint"),
                               delete, classes="ctl sf-delete"))
        box = self.query_one("#sf-rows", VerticalScroll)
        self._loading = True
        box.remove_children()
        box.mount_all(rows)
        self._wmap = made
        self.call_after_refresh(self._loaded, pending)

    def _loaded(self, pending: dict) -> None:
        self._loading = False
        self._usd_notes()
        self._when()
        for rk in pending:
            self._mark(rk, "pending")

    def _editor(self, rk: str, st: data.Setting, staged: Optional[tuple]):
        wid = self._wid(rk)
        if not st.editable:
            shown = "••••••••" if st.kind == "secret" else st.shown
            return Static(shown, classes="sf-fixed", id=wid)
        value = staged[1] if staged else st.value
        if st.kind == "symbol":
            return self._symbol_editor(rk, st, value, self._gw)
        markets = (st.options or {}).get("markets") if st.kind == "input" else None
        if markets is not None:                    # another market: the gateway's to pick
            opts = [(x, x) for x in markets]
            if value and value not in markets:
                opts.insert(0, (str(value), value))
            w = FilterSelect(opts, value, id=wid,
                             placeholder=f"type to filter {len(markets)} markets")
            w.width_needed = max((len(x) for x in markets[:2000]), default=0) + 4
            return w
        opts = choices(st)
        if opts is not None:                       # every choice: a drop-down
            opts = [(lbl, NONE if v is None else v) for lbl, v in opts]
            cur = NONE if value is None else value
            ok = any(same(v, cur) for _, v in opts)
            sel = Select(opts, value=cur if ok else Select.NULL, allow_blank=not ok,
                         compact=True, id=wid)
            sel.width_needed = dropdown_width(opts)
            return sel
        text = edit.as_text(st) if staged is None else (
            str(value) if isinstance(value, str) else repr(value))
        w = Input(text, compact=True, id=wid,
                  placeholder="required" if st.missing else "empty = None")
        w.set_class(st.inherited and staged is None, "-default")
        w.width_needed = len(text) + 4            # the text, a cursor, a column either side
        return w

    def _shown(self, rk: str):
        """What a row's box holds now (typed, unsaved included)."""
        try:
            w = self._field(rk)
        except Exception:                                    # noqa: BLE001
            return None
        return w.value if isinstance(w, Input) else self.settings[rk].value

    def _when(self) -> None:
        """Rows an input's ``when`` rule hides, by the boxes as they read
        now (a choice just picked included). Nothing to do (and nothing
        touched) for a strategy whose inputs have no rule."""
        ruled = [(rk, st) for rk, st in self.settings.items()
                 if st.spec is not None and getattr(st.spec, "when", None)]
        if not ruled:
            return
        names = {k for _rk, st in ruled for k in st.spec.when}
        values = {}
        for rk, st in self.settings.items():
            if st.name not in names:
                continue
            for w in self._find(self._wid(rk)):
                v = getattr(w, "value", st.value)
                blank = v is getattr(Select, "BLANK", object()) or \
                    v is getattr(Select, "NULL", object()) or v == NONE
                values[st.name] = st.value if blank else v
        for rk, st in ruled:
            show = st.spec.shown_for(values)
            for row in self._find(self._wid(rk) + "-row"):
                if row.display != show:
                    row.display = show

    def _usd_notes(self) -> None:
        """Every row's rough USD figure, from the boxes as they read now."""
        if self.strategy is None:
            return
        px, src = self.price if self.price else (None, "")
        unit = self.strategy.unit_label or ""
        order = None
        for rk, st in self.settings.items():
            if st.name.upper() == ORDER_SIZE:
                try:
                    order = float(self._shown(rk))
                except (TypeError, ValueError):
                    order = None
        for rk, st in self.settings.items():
            for w in (x for x in self._find(f"{self._wid(rk)}-usd") if isinstance(x, Static)):
                note = usd_note(st.name, self._shown(rk), px, unit, order)
                w.update(note or "")
                w.tooltip = f"at {money(px)} ({src}), the quote taken as USD" if px else (
                    "no price yet: start the bot, or the ATJ Feed gateway")

    # ── the symbol: one of the shown gateway's markets ──────────────────────
    def _markets(self, gw: Optional[str]):
        st = self.settings.get(self._sym_rk or "")
        return ((st.options or {}).get(gw) if st is not None and gw else None)

    def _symbol_editor(self, rk: str, st: data.Setting, value, gw: Optional[str]):
        """Nothing before a gateway is picked; the gateway's markets to
        filter; a text box where it lists none."""
        wid = self._wid(rk)
        m = self._markets(gw)
        if gw is None or m is None:
            return Static("pick a GATEWAY first", classes="sf-hint", id=wid)
        if m.symbols is None:
            w = Input(value or "", compact=True, id=wid,
                      placeholder="the venue's symbol, e.g. BTC/USD")
            w.width_needed = len(value or "") + 4
            return w
        opts = [(x, x) for x in m.symbols]
        if value and value not in m.symbols:
            opts.insert(0, (value, value))
        w = FilterSelect(opts, value, placeholder=f"type to filter {len(m.symbols)} markets",
                         id=wid)
        w.width_needed = max((len(x) for x in m.symbols[:2000]), default=0) + 4
        return w

    def symbol_on(self, sym: Optional[str], gw: Optional[str]) -> bool:
        """*sym* is a market the gateway *gw* offers this strategy."""
        m = self._markets(gw)
        if not sym or m is None:
            return False
        if m.symbols is None:          # no list: the same venue keeps its symbol
            return self.strategy is not None and m.exchange == self.strategy.exchange
        return sym in m.symbols

    def _symbol_problem(self, value) -> Optional[str]:
        if not value:
            return None
        if self._gw is None:
            return "pick a GATEWAY first"
        m = self._markets(self._gw)
        if m is not None and m.symbols is not None and value not in m.symbols:
            who = m.taken.get(value)
            return (f"already traded through this gateway by {who.text()}" if who
                    else f"not a market of {self._gw}")
        return None

    def _gateway_moved(self, gw: Optional[str]) -> None:
        """GATEWAY now shows *gw*: SYMBOL's list becomes that gateway's;
        the symbol kept where it carries it (the saved one first), else none."""
        rk = self._sym_rk
        if rk is None or same(gw, self._gw):
            return
        self._gw = gw
        st = self.settings[rk]
        target = next((x for x in (st.value, self._sym_value) if self.symbol_on(x, gw)), None)
        self._sym_value = target
        self.invalid.pop(rk, None)
        cleared = same(target, st.value)
        self.call_later(self._swap_symbol, rk, target, gw, None if cleared else "pending")
        self.post_message(self.Changed(rk, st, target, cleared=cleared))

    async def _swap_symbol(self, rk: str, value, gw: Optional[str], how) -> None:
        try:
            old = self._field(rk)
        except Exception:                                    # noqa: BLE001 (rebuilt)
            return
        row = old.parent
        new = self._symbol_editor(rk, self.settings[rk], value, gw)
        if isinstance(new, (Input, FilterSelect)):
            new.styles.width = self._width
        self._loading = True
        await old.remove()
        await row.mount(new)
        if new.id:
            self.__dict__.setdefault("_wmap", {})[new.id] = new
        self._loading = False
        self._mark(rk, how)

    def _set_widget(self, w, st: data.Setting) -> None:
        if isinstance(w, FilterSelect):
            if not same(w.value, st.value):
                w.value = st.value
        elif isinstance(w, Input):
            text = edit.as_text(st)
            if w.value != text:
                self._loading = True
                w.value = text
                self.call_after_refresh(setattr, self, "_loading", False)
            w.set_class(st.inherited, "-default")
        elif isinstance(w, Select):
            cur = NONE if st.value is None else st.value
            if not same(w.value, cur) and not w.expanded:
                with w.prevent(Select.Changed):
                    w.value = cur
        elif isinstance(w, Static):
            w.update("••••••••" if st.kind == "secret" else st.shown)

    def _mark(self, rk: str, how: Optional[str]) -> None:
        for w in self._find(self._wid(rk)) + self._find(f"{self._wid(rk)}-name"):
            w.set_class(how == "pending", "-pending")
            w.set_class(how == "invalid", "-invalid")
            if how and isinstance(w, Input):
                w.set_class(False, "-default")

    def _row_key(self, widget) -> Optional[str]:
        """The setting a widget (or a widget inside its field) edits."""
        ids = {self._wid(rk): rk for rk in self.settings}
        for w in (widget, *widget.ancestors):
            if getattr(w, "id", None) in ids:
                return ids[w.id]
            if w is self:
                break
        return None

    def _field(self, rk: str):
        found = self._find(self._wid(rk))
        if not found:
            return self.query_one(f"#{self._wid(rk)}")    # raises as it always did
        return found[0]

    # ── typing ───────────────────────────────────────────────────────────────
    def _check(self, widget) -> None:
        rk = self._row_key(widget)
        if rk is None or self.strategy is None:
            return
        st = self.settings[rk]
        raw = widget.value
        if isinstance(widget, Select):
            raw = None if raw == NONE or raw is Select.NULL else raw
        try:
            value = edit.parse(st, raw)
            why = edit.problem(self.strategy, st, value)
            if st.kind == "symbol":
                self._sym_value = value
                why = why or self._symbol_problem(value)
            if why and st.kind == "live" and value is True:
                # LIVE's own check reads the FILES: the unsaved inputs are
                # checked again when it is saved
                why = None
        except ValueError as e:
            why, value = str(e), None
        if st.kind == "live":
            if not why and value is True and not same(value, st.value):
                # going LIVE: "are you sure?" next to the input; the change
                # counts only once confirmed there
                self.invalid.pop(rk, None)
                self._mark(rk, None)
                self.post_message(self.Changed(rk, st, None, cleared=True))
                self.call_later(self._ask_live, rk)
                return
            self.call_later(self._drop_live_ask)
        if why:
            self.invalid[rk] = why
            self._mark(rk, "invalid")
            self.post_message(self.Changed(rk, st, None, cleared=True))
        else:
            self.invalid.pop(rk, None)
            cleared = same(value, st.value)
            self._mark(rk, None if cleared else "pending")
            self.post_message(self.Changed(rk, st, value, cleared=cleared))
        if st.kind == "gateway" and not why:
            self._gateway_moved(value)

    # ── going LIVE: confirmed next to the input ─────────────────────────────
    async def _ask_live(self, rk: str) -> None:
        await self._drop_live_ask()
        try:
            row = self._field(rk).parent
        except Exception:                                    # noqa: BLE001 (rebuilt)
            return
        market = self.strategy.market if self.strategy is not None else "its market"
        self._live_rk = rk
        ask = Horizontal(
            Static(f"Are you sure? At its next start the bot sends REAL orders to {market} "
                   f"with the account's money.", classes="sf-ask"),
            Button("Yes, go LIVE", id="sf-live-yes", compact=True, classes="-danger"),
            Button("No", id="sf-live-no", compact=True),
            classes="sf-confirm", id="sf-live-confirm")
        await row.parent.mount(ask, after=row)
        ask.scroll_visible()

    async def _drop_live_ask(self) -> None:
        for w in self.query("#sf-live-confirm"):
            await w.remove()

    @on(Button.Pressed, "#sf-live-yes, #sf-live-no")
    async def _live_answer(self, event: Button.Pressed) -> None:
        event.stop()
        rk = getattr(self, "_live_rk", None)
        await self._drop_live_ask()
        st = self.settings.get(rk or "")
        if st is None:
            return
        if event.button.id == "sf-live-yes":
            self._mark(rk, "pending")
            self.post_message(self.Changed(rk, st, True, cleared=False))
            return
        self._set_widget(self._field(rk), st)              # No: back to the saved value
        self._mark(rk, None)
        self.post_message(self.Changed(rk, st, None, cleared=True))

    @on(Picker.Changed)
    def _picked(self, event: Picker.Changed) -> None:
        event.stop()
        if not self._loading:
            self._check(event.picker)

    @on(Input.Changed)
    @on(Select.Changed)
    def _changed(self, event) -> None:
        event.stop()
        if not self._loading:
            self._check(event.control)
            self._usd_notes()
            self._when()

    @on(Input.Submitted)
    def _submitted(self, event: Input.Submitted) -> None:
        event.stop()
        rk = self._row_key(event.input)
        st = self.settings.get(rk or "")
        if st is not None and st.kind == "name":
            # the name applies at once (a running bot keeps on): Enter saves it
            self.post_message(self.SaveAsked(rk))
            return
        self.screen.focus_next()

    def on_key(self, event: events.Key) -> None:
        if event.key != "escape":
            return
        w = self.app.focused
        rk = self._row_key(w) if w is not None else None
        if rk is None:
            return
        event.stop()
        event.prevent_default()
        st = self.settings[rk]
        self.invalid.pop(rk, None)
        if st.kind == "symbol" and not same(self._gw, self._saved_gateway()):
            # another gateway shown: the saved symbol only where it carries it
            keep = st.value if self.symbol_on(st.value, self._gw) else None
            self._sym_value = keep
            w = self._field(rk)
            if isinstance(w, (FilterSelect, Input)):
                w.value = keep if isinstance(w, FilterSelect) else (keep or "")
            cleared = same(keep, st.value)
            self._mark(rk, None if cleared else "pending")
            self.post_message(self.Changed(rk, st, keep, cleared=cleared))
            return
        if st.kind == "symbol":
            self._sym_value = st.value
        if st.kind == "live":
            self.call_later(self._drop_live_ask)
        self._set_widget(self._field(rk), st)
        self._mark(rk, None)
        self.post_message(self.Changed(rk, st, None, cleared=True))
        if st.kind == "gateway":
            self._gateway_moved(st.value)

    def _saved_gateway(self) -> Optional[str]:
        return next((st.value for st in self.settings.values() if st.kind == "gateway"), None)

    def focus_first(self) -> None:
        for w in self.query("#sf-rows Input, #sf-rows Select"):
            w.focus()
            return
