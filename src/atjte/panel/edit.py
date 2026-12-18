"""Editing a strategy's settings from the Strategy Panel — the logic, with
no UI (the form is the web panel's, :func:`atjte.panel.webactions.strategy_form`).

A setting is one row of :func:`atjte.panel.data.settings_sections`. What
may be edited, and how a typed value is read and checked:

- an imported type's INPUT and the engine's own settings (``engine``):
  by their spec, with :func:`atjte.custom_types.input_error` — the same
  check the bot makes at start;
- ``LIVE_TRADING``: True or False; True only once every input of the type
  is valid and the limits a LIVE start needs are set (the bot refuses
  otherwise, so the panel says so first);
- any OTHER literal the strategy's file sets: a Python literal, of the
  same kind as before (a number stays a number);
- the project's GATEWAY and SYMBOL (the market): written into the
  project's ``project_settings.py`` (:func:`atjte.panel.importer.switch_gateway`
  / ``set_symbol``), never while its bot runs; the rest of the identity
  (venue, account, market kind) follows from them;
- never the strategy type, or a secret (never shown).

Every change is written into the strategy's ``strategy_settings.py`` only
— the file the bot reads last, so it wins over the project's and the
engine's defaults — by :func:`atjte.settings_io.write_settings` (the value
replaced in place, comments and layout kept) or appended when the file
does not set it yet. A save is refused when the file changed since the
dialog read it. A running bot reads its settings at start: the change
takes effect at its next start.
"""
from __future__ import annotations

import ast
import hashlib
import math
from pathlib import Path
from typing import Any, Optional

from .. import custom_types as ct
from .. import literals, settings_io
from . import data

LIVE_FILE = "strategy_settings.py"
TEMPLATE_FILE = "strategy_settings_template.py"
#: what a LIVE start of the single engine needs set (its own refusal)
LIVE_NEEDS = ("MAX_POSITION_UNITS", "MAX_DAILY_LOSS_USD")
_NONE_WORDS = ("", "none", "null", "unset")


def why_not_editable(st: data.Setting) -> Optional[str]:
    if st.kind == "identity":
        return "it follows the strategy's GATEWAY and SYMBOL: change those instead"
    if st.kind == "type":
        return "the strategy's type is fixed: import another strategy instead"
    if st.kind == "secret":
        return "a secret is never shown or edited here: edit the file itself"
    return None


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


def digest(s: data.Strategy) -> str:
    """The settings file as the dialog read it (a save checks it is still so)."""
    try:
        return hashlib.sha256(s.settings_file.read_bytes()).hexdigest()
    except OSError:
        return ""


def as_text(st: data.Setting) -> str:
    """The value as the editor's text box shows it."""
    v = st.value
    if v is None:
        return ""
    if isinstance(v, str):
        return v                                     # a string: no quotes
    return repr(v)


def _number(raw: str, integer: bool):
    text = raw.strip().replace("_", "").replace(",", "")
    try:
        v = int(text) if integer or text.lstrip("+-").isdigit() else float(text)
    except ValueError:
        raise ValueError("a whole number" if integer else "a number") from None
    if isinstance(v, float) and not math.isfinite(v):
        raise ValueError("a finite number")
    return v


def parse(st: data.Setting, raw: Any) -> Any:
    """The value *raw* (the text typed, or a dropdown's value) stands for;
    ValueError says why it is not one. Not yet checked against the spec:
    :func:`problem` does that."""
    if not isinstance(raw, str):
        return raw                                   # a dropdown's own value
    spec = st.spec
    if spec is None and isinstance(st.value, str):   # a string in the file: typed bare
        text = raw.strip()
        if text in ("", "None"):
            return None
        if len(text) >= 2 and text[0] == text[-1] and text[0] in "'\"":
            try:
                v = ast.literal_eval(text)            # typed in quotes: the same
                if isinstance(v, str):
                    return v
            except (ValueError, SyntaxError):
                pass
        return text
    if spec is None:                                 # another literal in the file
        try:
            v = ast.literal_eval(raw.strip())
        except (ValueError, SyntaxError, TypeError):
            raise ValueError("a Python value: a number, True / False, None, a text in "
                             "quotes, a list […] or a dict {…}") from None
        old = st.value
        if old is not None and v is not None:
            same = (isinstance(old, bool) == isinstance(v, bool)) and (
                isinstance(v, type(old)) or (isinstance(old, (int, float))
                                             and isinstance(v, (int, float))))
            if not same:
                raise ValueError(f"was a {type(old).__name__}: keep it one "
                                 f"(or None)")
        return v
    if raw.strip().lower() in _NONE_WORDS:
        return None
    t = spec.type
    if t in ("number", "integer"):
        return _number(raw, t == "integer")
    if t == "boolean":
        low = raw.strip().lower()
        if low in ("true", "yes", "on", "1"):
            return True
        if low in ("false", "no", "off", "0"):
            return False
        raise ValueError("True or False")
    if t == "number_list":
        try:
            v = ast.literal_eval(raw.strip())
        except (ValueError, SyntaxError, TypeError):
            raise ValueError("a list of numbers, e.g. [1.0, 2.5]") from None
        return list(v) if isinstance(v, tuple) else v
    if t == "choice":
        for c in spec.choices:
            if raw.strip() == str(c):
                return c
        raise ValueError("one of " + ", ".join(repr(c) for c in spec.choices))
    text = raw.strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "'\"":
        text = text[1:-1]                            # quotes typed out of habit
    return text


def problem(s: data.Strategy, st: data.Setting, value: Any) -> Optional[str]:
    """Why *value* cannot be saved for *st* (None: it can)."""
    why = why_not_editable(st)
    if why:
        return why
    if st.kind == "name":
        n = " ".join(str(value or "").split())
        return f"at most {data.MAX_NAME} characters" if len(n) > data.MAX_NAME else None
    # a running bot keeps the gateway and symbol it started with: saving one
    # tells the user to Restart it (app.save_pending)
    if st.spec is not None:
        err = ct.input_error(st.spec, value)
        if err:
            return err
    if st.kind == "live" and value is True:
        return live_problem(s)
    return None


def live_problem(s: data.Strategy) -> Optional[str]:
    """Why the strategy cannot go LIVE as its files stand (None: it can)."""
    if not s.assigned:
        return ("pick its GATEWAY, SYMBOL, HEDGE GATEWAY and HEDGE SYMBOL first" if s.cross
                else "pick its GATEWAY and SYMBOL first")
    values = data.resolved(s)
    errs = ct.check_values(s.manifest, values) if s.manifest is not None else []
    # the arb engine caps the position by the type's own inputs (no engine cap)
    live_needs = ("MAX_DAILY_LOSS_USD",) if s.cross else LIVE_NEEDS
    needs = [n for n in live_needs
             if not (n == "MAX_DAILY_LOSS_USD" and values.get("REQUIRE_DAILY_LOSS_LIMIT") is False)
             and not (n == "MAX_POSITION_UNITS" and values.get("REQUIRE_POSITION_CAP") is False)]
    errs += [f"{n}: a LIVE start needs it set" for n in needs
             if values.get(n) is None and not any(e.startswith(n + ":") for e in errs)]
    if errs:
        return "set these first — " + "; ".join(errs)
    return None


def source(value: Any) -> str:
    """The Python source written for *value*."""
    text = repr(value)
    settings_io.validate_literal(text)
    return text


def save(s: data.Strategy, st: data.Setting, value: Any, read_digest: str) -> Path:
    """Write *value* for *st* into the strategy's ``strategy_settings.py``
    (created from its template first when the strategy never ran); returns
    the file. Raises ValueError, written for the user, and writes nothing,
    when the value is refused or the file changed since *read_digest*."""
    err = problem(s, st, value)
    if err:
        raise ValueError(err)
    if st.kind == "name":                  # the panel's own file: a running bot keeps on
        data.set_display_name(s.project_dir, value or "")
        return s.project_dir / data.PANEL_FILE
    if st.kind in ("gateway", "symbol", "hedge_gateway", "hedge_symbol"):
        # the project's file, not the strategy's: its gateway routing / market
        from . import importer
        from .. import workspace
        ws = workspace.from_root(s.project_dir.parent.parent)
        if st.kind == "gateway":
            return importer.switch_gateway(ws, s.project_dir, value or None)
        if st.kind == "hedge_gateway":
            return importer.switch_hedge(ws, s.project_dir, value or None)
        if st.kind == "hedge_symbol":
            return importer.set_hedge_symbol(ws, s.project_dir, value or None)
        return importer.set_symbol(ws, s.project_dir, value or None)
    if digest(s) != read_digest:
        raise ValueError("the settings file changed since this dialog read it: "
                         "close it and edit again")
    live = s.dir / LIVE_FILE
    if not live.is_file():
        tmpl = s.dir / TEMPLATE_FILE
        if not tmpl.is_file():
            raise ValueError(f"{s.dir} has neither {LIVE_FILE} nor {TEMPLATE_FILE}")
        live.write_text(tmpl.read_text(encoding="utf-8"), encoding="utf-8")
    text = source(value)
    try:
        if st.name in literals.read_literals(live) or _assigned(live, st.name):
            settings_io.write_settings(live, {st.name: text})
        else:
            settings_io.append_settings(live, {st.name: (text, st.label or "")})
    except (KeyError, ValueError, SyntaxError, OSError) as e:
        raise ValueError(f"could not write {live.name}: {e}") from e
    back = literals.read_literals(live).get(st.name, object())
    if back != value or type(back) is not type(value):
        raise ValueError(f"{live.name} does not read back {st.name} = {text}: check the file")
    return live


def _assigned(path: Path, name: str) -> bool:
    """*name* assigned at the top of *path*, literal or not (write_settings
    replaces it in place rather than appending a second one)."""
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"))
    except (OSError, SyntaxError):
        return False
    return any(isinstance(n, ast.Assign) and len(n.targets) == 1
               and isinstance(n.targets[0], ast.Name) and n.targets[0].id == name
               for n in tree.body)
