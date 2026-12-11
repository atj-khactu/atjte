"""The Run dialog: a backtest set up by hand (the same thing Lambda's
``run_backtest`` does) — the template, the bar set, every input of the
template (prefilled with the file's last values, else the defaults), the
simulator's fees and spread, an optional sweep and date range. Dismissed
with the job's fields, or None."""
from __future__ import annotations

import ast
import json
from typing import Any, Optional

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, Input, Static

from .. import custom_types as ct
from ..panel.pickers import Picker, picker
from ..panel.theme import AMBER, DIM, GREEN, RED
from . import library

CSS = f"""
RunScreen {{ align: center middle; background: #000000 60%; }}
#rs-box {{ width: 96; max-width: 96%; height: 90%; border: round {GREEN};
           background: #1a1a1a; padding: 0 2; }}
#rs-head {{ height: auto; margin: 1 0; }}
.rs-row {{ height: 1; margin: 0 0 0 0; }}
.rs-label {{ width: 34; color: #b3b3b3; }}
.rs-row Input {{ width: 1fr; background: #262626; }}
.rs-row Input:focus {{ background: #11463a; }}
.rs-help {{ height: auto; color: {DIM}; padding: 0 0 0 34; }}
.rs-sect {{ height: 1; margin: 1 0 0 0; color: {GREEN}; text-style: bold; }}
#rs-scroll {{ height: 1fr; }}
#rs-inputs {{ height: auto; }}
#rs-msg {{ height: auto; }}
#rs-buttons {{ height: 1; margin: 1 0; }}
#rs-buttons Button {{ background: #11463a; color: {GREEN}; text-style: bold; min-width: 10;
                      margin: 0 1 0 0; }}
#rs-buttons Button:focus {{ background: #00a37c; color: #1a1a1a; }}
"""

SIM_FIELDS = (("half_spread_bps", "Half spread (bps of the close)", 1.0),
              ("maker_fee_bps", "Maker fee (bps)", 1.5),
              ("taker_fee_bps", "Taker fee (bps)", 4.5),
              ("capital", "Capital for return % (optional)", None))


def parse_value(inp: ct.Input, text: str) -> Any:
    text = (text or "").strip()
    if text == "" or text.lower() == "none":
        return None
    if inp.type == "text":
        return text
    if inp.type == "integer":
        return int(float(text))
    if inp.type == "number":
        return float(text)
    if inp.type == "boolean":
        return text.lower() in ("true", "1", "yes", "on")
    if inp.type == "number_list":
        return [float(x) for x in json.loads(text if text.startswith("[") else f"[{text}]")]
    try:
        return ast.literal_eval(text)
    except (ValueError, SyntaxError):
        return text


def parse_sweep(text: str) -> dict:
    """``NAME=1,2,3; OTHER=a,b`` → ``{NAME: [1, 2, 3], OTHER: ['a', 'b']}``."""
    out = {}
    for part in (text or "").split(";"):
        if not part.strip():
            continue
        name, _, vals = part.partition("=")
        if not vals.strip():
            raise ValueError(f"sweep {part.strip()!r}: NAME=v1,v2,…")
        values = []
        for v in vals.split(","):
            v = v.strip()
            try:
                values.append(ast.literal_eval(v))
            except (ValueError, SyntaxError):
                values.append(v)
        out[name.strip().upper()] = values
    return out


def _shown(v: Any) -> str:
    if v is None:
        return ""
    if isinstance(v, (list, tuple)):
        return json.dumps(list(v))
    return str(v)


class RunScreen(ModalScreen[Optional[dict]]):
    BINDINGS = [Binding("escape", "close", "close", show=False)]

    def __init__(self, ws, setup: dict, templates: list, bar_sets: list) -> None:
        super().__init__()
        self.ws = ws
        self.setup = dict(setup or {})
        self.templates = [t for t in templates if t.runnable]
        self.bar_sets = bar_sets
        self.template: Optional[library.Template] = None

    def compose(self) -> ComposeResult:
        head = Text("Run a backtest\n", style=f"bold {GREEN}")
        head.append("A template's own code, replayed on a bar set (Lambda runs the same).",
                    style=DIM)
        t_opts = [(f"{t.label}  ({t.source})", t.name) for t in self.templates]
        b_opts = [(f"{s.symbol} {s.timeframe} · {s.rows:,} bars · {s.exchange}", s.id)
                  for s in self.bar_sets]
        t0 = self.setup.get("template") if any(
            v == self.setup.get("template") for _l, v in t_opts) else (
            t_opts[0][1] if t_opts else None)
        b0 = self.setup.get("bars") if any(v == self.setup.get("bars") for _l, v in b_opts) \
            else (b_opts[0][1] if b_opts else None)
        sim = self.setup.get("sim") or {}
        with Vertical(id="rs-box"):
            yield Static(head, id="rs-head")
            with VerticalScroll(id="rs-scroll"):
                with Horizontal(classes="rs-row"):
                    yield Static("Template", classes="rs-label")
                    yield picker(t_opts, t0, id="rs-template")
                with Horizontal(classes="rs-row"):
                    yield Static("Bar set", classes="rs-label")
                    yield picker(b_opts, b0, id="rs-bars")
                yield Static("INPUTS", classes="rs-sect")
                yield Vertical(id="rs-inputs")
                yield Static("SIMULATOR", classes="rs-sect")
                for name, label, default in SIM_FIELDS:
                    with Horizontal(classes="rs-row"):
                        yield Static(label, classes="rs-label")
                        yield Input(_shown(sim.get(name, default)), id=f"rs-sim-{name}",
                                    compact=True)
                with Horizontal(classes="rs-row"):
                    yield Static("Fill", classes="rs-label")
                    yield picker([("through the price (low < buy)", "through"),
                                  ("touching it (low <= buy)", "touch")],
                                 sim.get("fill") or "through", id="rs-fill")
                yield Static("RANGE AND SWEEP", classes="rs-sect")
                for key, label in (("since", "From (YYYY-MM-DD, optional)"),
                                   ("until", "Until (YYYY-MM-DD, optional)")):
                    with Horizontal(classes="rs-row"):
                        yield Static(label, classes="rs-label")
                        yield Input(_shown(self.setup.get(key)), id=f"rs-{key}", compact=True)
                with Horizontal(classes="rs-row"):
                    yield Static("Sweep (NAME=1,2,3; …)", classes="rs-label")
                    yield Input("; ".join(f"{k}={','.join(map(str, v))}" for k, v in
                                          (self.setup.get("sweep") or {}).items()),
                                id="rs-sweep", compact=True)
            yield Static(id="rs-msg")
            with Horizontal(id="rs-buttons"):
                yield Button("Run", id="rs-run", compact=True)
                yield Button("Cancel", id="rs-cancel", compact=True)

    def on_mount(self) -> None:
        if not self.templates:
            self._msg("no runnable template: import one on the Strategy Panel, or use a "
                      "built-in one", RED)
        if not self.bar_sets:
            self._msg("no bar set yet: fetch or import one on the Data tab", RED)
        self.call_later(self._fill_inputs)

    def _msg(self, text: str, style: str = AMBER) -> None:
        self.query_one("#rs-msg", Static).update(Text(text, style=style))

    async def _fill_inputs(self) -> None:
        name = self.query_one("#rs-template", Picker).value
        self.template = next((t for t in self.templates if t.name == name), None)
        box = self.query_one("#rs-inputs", Vertical)
        await box.remove_children()
        if self.template is None or self.template.manifest is None:
            return
        same = self.setup.get("template") == self.template.name
        values = dict(self.setup.get("inputs") or {}) if same else {}
        rows = []
        for i in self.template.manifest.inputs:
            v = values.get(i.name, i.default if i.has_default else None)
            label = i.text_label + (" *" if i.required else "")
            row = Horizontal(classes="rs-row")
            if i.type == "choice":
                field = picker([(str(c), c) for c in i.choices], v, id=f"rs-in-{i.name}")
            elif i.type == "boolean":
                field = picker([("True", True), ("False", False)], bool(v),
                               id=f"rs-in-{i.name}")
            else:
                field = Input(_shown(v), id=f"rs-in-{i.name}", compact=True,
                              placeholder="required" if i.required else "")
            rows.append((row, Static(label, classes="rs-label"), field))
        for row, label, field in rows:
            await box.mount(row)
            await row.mount(label, field)

    def on_picker_changed(self, event: Picker.Changed) -> None:
        if event.picker.id == "rs-template":
            self.call_later(self._fill_inputs)

    def _collect(self) -> dict:
        t = self.template
        if t is None or t.manifest is None:
            raise ValueError("pick a template")
        bars = self.query_one("#rs-bars", Picker).value
        if not bars:
            raise ValueError("pick a bar set (fetch or import one on the Data tab)")
        inputs, errs = {}, []
        for i in t.manifest.inputs:
            w = self.query_one(f"#rs-in-{i.name}")
            try:
                v = w.value if isinstance(w, Picker) else parse_value(i, w.value)
            except (ValueError, TypeError) as e:
                errs.append(f"{i.name}: {e}")
                continue
            if v is None and not i.required:
                continue
            err = ct.input_error(i, v)
            if err:
                errs.append(f"{i.name}: {err}")
            inputs[i.name] = v
        if errs:
            raise ValueError("; ".join(errs))
        sim = {}
        for name, _label, _d in SIM_FIELDS:
            text = self.query_one(f"#rs-sim-{name}", Input).value.strip()
            if text:
                sim[name] = float(text)
        sim["fill"] = self.query_one("#rs-fill", Picker).value or "through"
        return {"template": t.name, "bars": bars, "inputs": inputs, "sim": sim,
                "sweep": parse_sweep(self.query_one("#rs-sweep", Input).value),
                "since": self.query_one("#rs-since", Input).value.strip() or None,
                "until": self.query_one("#rs-until", Input).value.strip() or None}

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "rs-cancel":
            self.dismiss(None)
            return
        if event.button.id == "rs-run":
            try:
                job = self._collect()
            except (ValueError, TypeError) as e:
                self._msg(str(e), RED)
                return
            self.dismiss(job)

    def action_close(self) -> None:
        self.dismiss(None)
