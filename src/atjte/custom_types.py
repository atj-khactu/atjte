"""IMPORTED (custom) strategy types: a strategy written against atjte in its
own folder, outside the library's ``atjte.strategy_types``, installed into
the workspace's TYPE LIBRARY and run like any library type.

THE PACKAGE (a folder, or a ``.zip`` of one)::

    spread_band/
        strategy.json      the MANIFEST (below) — read, never imported
        spread_band.py     the entry module (``entry``; default <name>.py)
        helpers.py ...     any other module it imports (the type folder is on
                           sys.path while it runs)

THE MANIFEST (``format`` :data:`FORMAT`, ``version`` 1)::

    {"format": "atjte-strategy-type", "version": 1,
     "name": "spread_band",                 # [a-z][a-z0-9_]{1,47}: folder + id
     "label": "Spread band", "description": "...",
     "base": "cross_exchange",              # BASES: what the code subclasses
     "entry": "spread_band.py",             # optional
     "class": "SpreadBandBot",              # optional: the bot class (else main())
     "min_atjte_version": "0.2.27", "min_acp_version": "0.1.25",   # optional
     "metadata": {                          # optional: shown before the import
        "author": "ATJ Research", "version": "1.2.0", "created": "2026-12-09",
        "tags": ["mean reversion", "gold"],
        "requirements": ["a Hyperliquid account with USDC margin"]},
     "legs": {
        "venue": {"exchange": "hyperliquid", "symbol": "XYZ-GOLD/USDC:USDC",
                  "market_kind": "swap", "unit_label": "oz"},
        "hedge": {"platform": "mt5", "symbol": "XAUUSD", "hedge_ratio": 1.0}},
     "inputs": [
        {"name": "BAND_WIDTH", "label": "Band width (spread points)",
         "type": "number", "default": 2.0, "min": 0, "exposed": true,
         "category": "Signal Settings", "help": "..."}, ...]}

METADATA (:class:`Metadata`, all optional) says who made the type and
what it needs that the manifest cannot check: ``author``, ``version`` (the
type's own, not the format's), ``created`` (YYYY-MM-DD), ``tags`` and
``requirements`` (plain sentences: "a Kraken account funded in USD"). The
Strategy Panel shows it beside the strategy before the import;
``atjte types new NAME`` writes a package with it filled in.

A Single-Exchange type depends on NO market and NO gateway: its venue leg's
``exchange`` and ``symbol`` are optional, only the market it was written
on (a hint: the panel's user picks the strategy's gateway and symbol), and
``market_kind`` (swap | spot | auto) is the only kind of market it needs.
A type may still say it runs ONLY somewhere, explicitly::

    "venue": {"market_kind": "swap",
              "supported": {"gateways": ["hyperliquid"],      # a gateway's name,
                            "symbols": ["BTC/USDC:USDC"]}}     #  kind or venue id

— the panel offers nothing else, and the bot refuses to start elsewhere
(:func:`market_errors`). A Cross-Exchange type still names both legs' markets.

``base`` (:data:`BASES`): ``cross_exchange`` — a :class:`atjte.sdk.cross_exchange.CrossExchangeBot`
(the arb engine: a venue leg quoted off a HEDGE leg, every fill hedged) with
legs ``venue`` + ``hedge``; ``single_exchange`` — a
:class:`atjte.sdk.single_exchange.SingleExchangeBot` (one venue, no hedge)
with the leg ``venue`` only.

INPUTS are the strategy's settings: each one is written into the strategy's
``strategy_settings.py`` at import (its ``default``, or ``None`` for a
``required`` input with none), checked against its spec before the bot
starts (:func:`check_values`), and — when ``exposed`` — offered on the
control panel's settings form with a validator built from the same spec. An
input may also name an ENGINE setting (``ORDER_OPS_PER_S``): it then
overrides the engine default for this strategy. Types (:data:`INPUT_TYPES`):
``number`` / ``integer`` (``min`` / ``max``), ``boolean``, ``text``,
``choice`` (``choices``), ``date`` (YYYY-MM-DD), ``time`` (HH:MM),
``number_list``. ``optional: true`` accepts None; ``size: true`` marks a
size in base units (``SIZE_UNIT = 'contracts'`` multiplies it). A
``required`` input must be exposed (else nobody could set it), and so must
one with no default.

A strategy folder runs an imported type when its settings say
``STRATEGY_TYPE = 'custom:<name>'`` (:func:`type_ref`); :mod:`atjte.runtime`
then loads ``<workspace>/strategy_types/<name>/`` (:func:`load_entry`).

Imported code is ordinary Python with the bot's rights: the panel shows its
:func:`code_hash` and asks before installing it. It reaches the platforms
only through the engine's gateway connectors, like every library type.
"""
from __future__ import annotations

import ast
import hashlib
import importlib.util
import json
import re
import shutil
import sys
import tempfile
import zipfile
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from types import ModuleType
from typing import Any, Optional

FORMAT = "atjte-strategy-type"
FORMAT_VERSION = 1
MANIFEST = "strategy.json"
#: what ``STRATEGY_TYPE`` says for an imported type: ``custom:<name>``
PREFIX = "custom:"
#: what the code may subclass -> (the engine a project runs, the legs it needs)
BASES = {"cross_exchange": ("arb", ("venue", "hedge")),
         "single_exchange": ("single", ("venue",))}
BASE_LABELS = {"cross_exchange": "Cross-Exchange", "single_exchange": "Single-Exchange"}
#: the platforms a hedge leg may be on (the MT5-wire gateways)
HEDGE_PLATFORMS = ("mt5", "ctrader", "ibkr", "finalto")
INPUT_TYPES = ("number", "integer", "boolean", "text", "choice", "date", "time",
               "number_list")
MARKET_KINDS = ("swap", "spot", "auto")
_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{1,47}$")
_INPUT_RE = re.compile(r"^[A-Z][A-Z0-9_]{0,63}$")
#: settings an input can never be: the project's identity and the switches
#: the panel alone sets (going live is a deliberate act, never an import)
RESERVED_INPUTS = frozenset({
    "STRATEGY_TYPE", "LIVE_TRADING", "ENGINE", "EXCHANGE_ID", "SYMBOL_VENUE",
    "SYMBOL_MT5", "MT5_MAGIC", "MARKET_KIND", "UNIT_LABEL", "HEDGE_RATIO",
    "VENUE_CLIENT", "VENUE_CLIENT_OPTIONS", "MT5_CLIENT", "MT5_CLIENT_OPTIONS",
    "ORDER_TRANSPORT"})
#: files never copied into the library (runtime state, caches)
_SKIP_NAMES = {"__pycache__", ".git", ".idea", ".vscode", "bot_state.json",
               "position_state.json", "stop.signal", "logs", "report",
               "strategy_settings.py"}
_SKIP_SUFFIXES = (".pyc", ".pyo")


class ManifestError(ValueError):
    """A package that cannot be installed or run — the message says why."""


# ── the manifest ─────────────────────────────────────────────────────────────

@dataclass
class Input:
    name: str
    type: str
    label: str = ""
    default: Any = None
    has_default: bool = False
    required: bool = False
    optional: bool = False
    exposed: bool = True
    size: bool = False
    minimum: Optional[float] = None
    maximum: Optional[float] = None
    choices: tuple = ()
    category: str = ""
    help: str = ""
    #: shown in the settings form only while each named input holds one of
    #: its listed values, e.g. ``{"QUOTE_MODE": ["fixed"]}`` (the bot still
    #: reads it: a field that does not apply is only hidden)
    when: Optional[dict] = None

    def shown_for(self, values: dict) -> bool:
        """Whether the form shows this input, given the others' *values*
        (by name; one not given counts as matching)."""
        for k, allowed in (self.when or {}).items():
            if k in values and values[k] not in allowed:
                return False
        return True

    @property
    def text_label(self) -> str:
        return self.label or self.name.replace("_", " ").capitalize()


@dataclass
class Metadata:
    """Who made a type and what it needs beyond the manifest (all optional)."""
    author: str = ""
    version: str = ""
    created: str = ""
    tags: tuple = ()
    requirements: tuple = ()

    def __bool__(self) -> bool:
        return bool(self.author or self.version or self.created or self.tags
                    or self.requirements)


#: metadata limits: what a panel line can show
META_TEXT_MAX = 80
META_LIST_MAX = 12
META_ITEM_MAX = 200


def parse_metadata(raw: Any) -> Metadata:
    """The manifest's ``metadata`` object (absent = empty)."""
    if raw is None:
        return Metadata()
    if not isinstance(raw, dict):
        raise ManifestError("metadata: an object")
    unknown = set(raw) - {"author", "version", "created", "tags", "requirements"}
    if unknown:
        raise ManifestError(f"metadata: unknown key(s) {', '.join(sorted(unknown))} "
                            f"(author, version, created, tags, requirements)")
    out = {}
    for key in ("author", "version", "created"):
        v = raw.get(key, "")
        if not isinstance(v, str):
            raise ManifestError(f"metadata.{key}: a string")
        if len(v) > META_TEXT_MAX:
            raise ManifestError(f"metadata.{key}: at most {META_TEXT_MAX} characters")
        out[key] = v.strip()
    if out["created"]:
        try:
            datetime.strptime(out["created"], "%Y-%m-%d")
        except ValueError:
            raise ManifestError(f"metadata.created {out['created']!r}: YYYY-MM-DD") from None
    for key in ("tags", "requirements"):
        v = raw.get(key, [])
        if not isinstance(v, list) or not all(isinstance(x, str) for x in v):
            raise ManifestError(f"metadata.{key}: a list of strings")
        if len(v) > META_LIST_MAX:
            raise ManifestError(f"metadata.{key}: at most {META_LIST_MAX}")
        if any(len(x) > META_ITEM_MAX for x in v):
            raise ManifestError(f"metadata.{key}: each at most {META_ITEM_MAX} characters")
        out[key] = tuple(x.strip() for x in v if x.strip())
    return Metadata(**out)


@dataclass
class Manifest:
    name: str
    label: str
    base: str
    entry: str
    legs: dict
    inputs: list[Input]
    description: str = ""
    cls: str = ""
    min_atjte_version: str = ""
    min_acp_version: str = ""
    metadata: Metadata = field(default_factory=Metadata)
    raw: dict = field(default_factory=dict)
    #: its own tabs under the price chart (:mod:`atjte.strategy_tabs`)
    tabs: list = field(default_factory=list)

    @property
    def engine(self) -> str:
        return BASES[self.base][0]

    @property
    def ref(self) -> str:
        return type_ref(self.name)

    def input(self, name: str) -> Optional[Input]:
        return next((i for i in self.inputs if i.name == name), None)

    @property
    def exposed(self) -> list[Input]:
        return [i for i in self.inputs if i.exposed]

    @property
    def size_settings(self) -> tuple[str, ...]:
        return tuple(i.name for i in self.inputs if i.size)


def type_ref(name: str) -> str:
    """The ``STRATEGY_TYPE`` value of imported type *name*."""
    return f"{PREFIX}{name}"


def is_custom(type_value: Optional[str]) -> bool:
    return isinstance(type_value, str) and type_value.startswith(PREFIX)


def name_of(type_value: str) -> str:
    """``custom:spread_band`` -> ``spread_band``."""
    return type_value[len(PREFIX):] if is_custom(type_value) else type_value


def _num(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _version_tuple(v: str) -> tuple:
    return tuple(int(x) for x in re.findall(r"\d+", str(v or ""))[:3])


def parse_input(raw: Any, where: str) -> Input:
    if not isinstance(raw, dict):
        raise ManifestError(f"{where}: an input is an object")
    name = str(raw.get("name") or "")
    if not _INPUT_RE.match(name):
        raise ManifestError(f"{where}: input name {name!r} must be UPPER_SNAKE_CASE")
    if name in RESERVED_INPUTS:
        raise ManifestError(f"{where}: {name} cannot be an input — the project's identity "
                            f"and the live switch are set by the panel, never by a type")
    typ = str(raw.get("type") or "")
    if typ not in INPUT_TYPES:
        raise ManifestError(f"{where} {name}: type {typ!r} is not one of {', '.join(INPUT_TYPES)}")
    inp = Input(name=name, type=typ, label=str(raw.get("label") or ""),
                has_default="default" in raw, default=raw.get("default"),
                required=bool(raw.get("required", False)),
                optional=bool(raw.get("optional", False)),
                exposed=bool(raw.get("exposed", True)),
                size=bool(raw.get("size", False)),
                category=str(raw.get("category") or ""), help=str(raw.get("help") or ""))
    for key, attr in (("min", "minimum"), ("max", "maximum")):
        if raw.get(key) is not None:
            if not _num(raw[key]) or typ not in ("number", "integer", "number_list"):
                raise ManifestError(f"{where} {name}: {key} is a number, on a numeric input")
            setattr(inp, attr, float(raw[key]))
    when = raw.get("when")
    if when is not None:
        if not isinstance(when, dict) or not all(
                isinstance(k, str) and isinstance(v, list) and v for k, v in when.items()):
            raise ManifestError(f"{where} {name}: when is {{\"INPUT\": [values]}}")
        inp.when = {k: tuple(v) for k, v in when.items()}
    if typ == "choice":
        ch = raw.get("choices")
        if not isinstance(ch, list) or not ch:
            raise ManifestError(f"{where} {name}: a choice input lists its choices")
        inp.choices = tuple(ch)
    if inp.size and typ != "number":
        raise ManifestError(f"{where} {name}: only a number input can be a size")
    if not inp.has_default and not inp.required:
        raise ManifestError(f"{where} {name}: give a default, or mark it required")
    if (inp.required or not inp.has_default) and not inp.exposed:
        raise ManifestError(f"{where} {name}: a required input must be exposed — "
                            f"nobody could set it otherwise")
    if inp.has_default and not (inp.required and inp.default is None):
        err = input_error(inp, inp.default)
        if err:
            raise ManifestError(f"{where} {name}: the default {inp.default!r} — {err}")
    return inp


SUPPORTED_KEYS = ("gateways", "symbols")


def _parse_supported(raw: Any) -> dict:
    """``legs.venue.supported``: ``{"gateways": [...], "symbols": [...]}``,
    each optional (empty / absent = any)."""
    if raw is None:
        return {k: [] for k in SUPPORTED_KEYS}
    if not isinstance(raw, dict):
        raise ManifestError("legs.venue.supported: an object with gateways and / or symbols")
    extra = set(raw) - set(SUPPORTED_KEYS)
    if extra:
        raise ManifestError(f"legs.venue.supported: only {', '.join(SUPPORTED_KEYS)} — "
                            f"not {', '.join(sorted(extra))}")
    out = {}
    for k in SUPPORTED_KEYS:
        v = raw.get(k) or []
        if isinstance(v, str):
            v = [v]
        if not isinstance(v, list) or not all(isinstance(x, str) and x.strip() for x in v):
            raise ManifestError(f"legs.venue.supported.{k}: a list of names")
        out[k] = [x.strip() for x in v]
    return out


def supported_of(leg: dict) -> dict:
    """The leg's ``supported`` (an older parse has none: any)."""
    sup = leg.get("supported") or {}
    return {k: list(sup.get(k) or []) for k in SUPPORTED_KEYS}


def gateway_supported(leg: dict, name: str = "", kind: str = "", exchange: str = "") -> bool:
    """May the type run through this gateway (its *name*, *kind* or venue
    id *exchange*)? Yes unless the type lists ``supported.gateways`` and
    none of them is it."""
    want = [w.lower() for w in supported_of(leg)["gateways"]]
    if not want:
        return True
    from . import venues
    have = {str(name).lower(), str(kind).lower(), venues.normalise(exchange or "")} - {""}
    return any(w in have or venues.normalise(w) in have for w in want)


def symbol_supported(leg: dict, symbol: str) -> bool:
    want = supported_of(leg)["symbols"]
    return not want or symbol in want


def supported_text(leg: dict) -> tuple[str, str]:
    """``(market, gateway)`` as the panel says them: what the type runs on."""
    sup = supported_of(leg)
    kind = leg.get("market_kind") or "auto"
    market = ("only " + ", ".join(sup["symbols"]) if sup["symbols"] else
              f"any {kind} market" if kind in ("spot", "swap") else "any market")
    gw = "only " + ", ".join(sup["gateways"]) if sup["gateways"] else "any gateway"
    return market, gw


def market_errors(m: "Manifest", exchange: str, symbol: str,
                  gateway: tuple[str, str] = ("", "")) -> list[str]:
    """Why a project of type *m* may not run on *symbol* on *exchange*
    through the gateway ``(name, kind)`` — the type's ``supported`` only."""
    leg = m.legs.get("venue") or {}
    out = []
    if not symbol_supported(leg, symbol):
        out.append(f"the type {m.name!r} runs only on "
                   + ", ".join(supported_of(leg)["symbols"]) + f", not {symbol or 'no symbol'}")
    if not gateway_supported(leg, gateway[0], gateway[1], exchange):
        out.append(f"the type {m.name!r} runs only through "
                   + ", ".join(supported_of(leg)["gateways"])
                   + f", not {gateway[0] or exchange or 'no gateway'}")
    return out


def _parse_legs(base: str, raw: Any) -> dict:
    need = BASES[base][1]
    if not isinstance(raw, dict):
        raise ManifestError("legs: an object naming " + " and ".join(need))
    extra = set(raw) - set(need)
    if extra:
        raise ManifestError(f"legs: a {BASE_LABELS[base]} strategy has the legs "
                            f"{', '.join(need)} — not {', '.join(sorted(extra))}")
    out = {}
    from . import venues
    for leg in need:
        r = raw.get(leg)
        if not isinstance(r, dict):
            raise ManifestError(f"legs.{leg} is missing")
        sym = str(r.get("symbol") or "").strip()
        # a Single-Exchange type names no market (only a hint, optional)
        free = base == "single_exchange" and leg == "venue"
        if not sym and not free:
            raise ManifestError(f"legs.{leg}.symbol is missing")
        if leg == "venue":
            ex = venues.normalise(str(r.get("exchange") or ""))
            if (ex or not free) and not venues.is_supported(ex):
                raise ManifestError(f"legs.venue.exchange {r.get('exchange')!r} is not a "
                                    f"supported exchange ({', '.join(venues.ids())})")
            kind = str(r.get("market_kind") or "auto").lower()
            if kind not in MARKET_KINDS:
                raise ManifestError(f"legs.venue.market_kind {kind!r}: one of "
                                    f"{', '.join(MARKET_KINDS)}")
            out[leg] = {"exchange": ex, "symbol": sym, "market_kind": kind,
                        "unit_label": str(r.get("unit_label") or ""),
                        "supported": _parse_supported(r.get("supported"))}
        else:
            plat = str(r.get("platform") or "mt5").lower()
            if plat not in HEDGE_PLATFORMS:
                raise ManifestError(f"legs.hedge.platform {plat!r}: one of "
                                    f"{', '.join(HEDGE_PLATFORMS)}")
            ratio = r.get("hedge_ratio", 1.0)
            if not _num(ratio) or ratio <= 0:
                raise ManifestError("legs.hedge.hedge_ratio is a number > 0")
            out[leg] = {"platform": plat, "symbol": sym, "hedge_ratio": float(ratio)}
    return out


def parse_manifest(raw: Any) -> Manifest:
    """The validated manifest of the JSON object *raw*; raises
    :class:`ManifestError` on anything that would not install or run."""
    if not isinstance(raw, dict) or raw.get("format") != FORMAT:
        raise ManifestError(f"not a strategy type manifest (format {FORMAT!r})")
    if int(raw.get("version") or 0) > FORMAT_VERSION:
        raise ManifestError(f"manifest version {raw.get('version')} is newer than this "
                            f"atjte reads ({FORMAT_VERSION}) — update ACP")
    name = str(raw.get("name") or "")
    if not _NAME_RE.match(name):
        raise ManifestError(f"name {name!r}: lower-case letters, digits and underscores, "
                            f"starting with a letter (it names the folder)")
    base = str(raw.get("base") or "")
    if base not in BASES:
        raise ManifestError(f"base {base!r}: one of {', '.join(BASES)}")
    entry = str(raw.get("entry") or f"{name}.py")
    if "/" in entry or "\\" in entry or not entry.endswith(".py"):
        raise ManifestError(f"entry {entry!r}: a .py file at the package's top level")
    inputs_raw = raw.get("inputs") or []
    if not isinstance(inputs_raw, list):
        raise ManifestError("inputs: a list")
    inputs, seen = [], set()
    for n, r in enumerate(inputs_raw):
        inp = parse_input(r, f"inputs[{n}]")
        if inp.name in seen:
            raise ManifestError(f"input {inp.name} is listed twice")
        seen.add(inp.name)
        inputs.append(inp)
    m = Manifest(name=name, label=str(raw.get("label") or name.replace("_", " ").capitalize()),
                 base=base, entry=entry, legs=_parse_legs(base, raw.get("legs")),
                 inputs=inputs, description=str(raw.get("description") or ""),
                 cls=str(raw.get("class") or ""),
                 min_atjte_version=str(raw.get("min_atjte_version") or ""),
                 min_acp_version=str(raw.get("min_acp_version") or ""),
                 metadata=parse_metadata(raw.get("metadata")), raw=raw)
    from . import strategy_tabs
    try:
        m.tabs = strategy_tabs.parse(raw.get("tabs"))
    except strategy_tabs.TabsError as e:
        raise ManifestError(str(e)) from None
    if m.min_atjte_version:
        from . import __version__
        have = _version_tuple(__version__)
        if have and have > (0,) and have < _version_tuple(m.min_atjte_version):
            raise ManifestError(f"needs atjte {m.min_atjte_version} or later "
                                f"(this is {__version__})")
    return m


def load_manifest(folder: Path) -> Manifest:
    p = Path(folder) / MANIFEST
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except OSError as e:
        raise ManifestError(f"no {MANIFEST} in {folder} ({e.strerror or e})") from None
    except ValueError as e:
        raise ManifestError(f"{p.name} is not valid JSON: {e}") from None
    return parse_manifest(raw)


# ── input values ─────────────────────────────────────────────────────────────

def input_error(inp: Input, v: Any) -> Optional[str]:
    """Why *v* is not a valid value of *inp* (None = it is). The panel's
    form and the bot's start both use this one check."""
    if v is None:
        if inp.optional:
            return None
        return "required: set a value" if inp.required else "None is not allowed here"
    t = inp.type
    if t in ("number", "integer"):
        if not _num(v) or (t == "integer" and not float(v).is_integer()):
            return "a whole number" if t == "integer" else "a number"
        return _bounds(inp, float(v))
    if t == "boolean":
        return None if isinstance(v, bool) else "True or False"
    if t == "text":
        return None if isinstance(v, str) else "a text in quotes"
    if t == "choice":
        return None if v in inp.choices else "one of " + ", ".join(repr(c) for c in inp.choices)
    if t == "date":
        if isinstance(v, str):
            try:
                datetime.strptime(v, "%Y-%m-%d")
                return None
            except ValueError:
                pass
        return "a date 'YYYY-MM-DD'"
    if t == "time":
        if isinstance(v, str) and re.match(r"^([01]\d|2[0-3]):[0-5]\d$", v):
            return None
        return "a time 'HH:MM'"
    if t == "number_list":
        if not isinstance(v, (list, tuple)) or not all(_num(x) for x in v):
            return "a list of numbers, e.g. [1.0, 2.5]"
        for x in v:
            err = _bounds(inp, float(x))
            if err:
                return f"every number {err}"
        return None
    return f"unknown input type {t!r}"


def _bounds(inp: Input, x: float) -> Optional[str]:
    if inp.minimum is not None and x < inp.minimum:
        return f"at least {inp.minimum:g}"
    if inp.maximum is not None and x > inp.maximum:
        return f"at most {inp.maximum:g}"
    return None


def check_values(m: Manifest, values: dict) -> list[str]:
    """Every input of *m* whose value in *values* (a strategy's resolved
    settings) is missing or invalid, as ``NAME: why`` lines."""
    out = []
    for inp in m.inputs:
        if inp.name not in values:
            if inp.has_default and not inp.required:
                continue                 # the file predates the input: its default runs
            out.append(f"{inp.name}: required: set a value")
            continue
        err = input_error(inp, values[inp.name])
        if err:
            out.append(f"{inp.name}: {err}")
    return out


def defaults(m: Manifest) -> dict:
    """``{NAME: value}`` the strategy runs when its file does not set NAME."""
    return {i.name: i.default for i in m.inputs if i.has_default}


# ── the settings file ────────────────────────────────────────────────────────

def _comment(text: str) -> str:
    return " ".join(str(text or "").split())


def settings_template(m: Manifest, values: Optional[dict] = None) -> str:
    """The ``strategy_settings_template.py`` of a strategy running *m*: the
    type reference, dry run, and every input (``values`` over its default;
    ``None`` for a required one nobody set). Literals only — the panel and
    the settings editor read it with an AST reader."""
    values = values or {}
    lines = [f'"""{m.label} — an imported strategy type ({BASE_LABELS[m.base]}).',
             "",
             f"The code is the workspace's strategy_types/{m.name}/ (its strategy.json",
             "lists the inputs below); this file holds THIS strategy's values. The",
             "control panel's settings form edits the exposed ones, and the bot",
             "checks every one against strategy.json before it starts.",
             '"""', "",
             f"STRATEGY_TYPE = {type_ref(m.name)!r}",
             "LIVE_TRADING = False             # every imported strategy starts in dry run",
             ""]
    if m.inputs:
        lines.append("# --- Inputs (strategy.json) ---")
    for i in m.inputs:
        v = values.get(i.name, i.default if i.has_default else None)
        note = _comment(i.text_label)
        if i.required and v is None:
            note = f"REQUIRED — {note}"
        if not i.exposed:
            note = f"{note} (not on the panel's form)"
        if i.help:
            lines.append(f"# {_comment(i.help)}")
        lines.append(f"{i.name} = {v!r}    # {note}")
    return "\n".join(lines) + "\n"


def write_strategy_folder(m: Manifest, dest: Path, values: Optional[dict] = None) -> Path:
    """Materialise a strategy running imported type *m* at *dest* (a
    project's ``strategies/<name>/``, created): the runtime shim and the
    settings template (:func:`settings_template`). The CODE stays in the
    type library — every project running the type shares it."""
    from . import templates
    dest = Path(dest)
    if dest.exists() and any(dest.iterdir()):
        raise FileExistsError(f"{dest} already exists")
    dest.mkdir(parents=True, exist_ok=True)
    (dest / f"{dest.name}.py").write_text(templates.shim_source(dest.name), encoding="utf-8")
    (dest / "strategy_settings_template.py").write_text(settings_template(m, values),
                                                        encoding="utf-8")
    return dest


# ── the type library ─────────────────────────────────────────────────────────

def types_dir(ws=None) -> Path:
    if ws is None:
        from . import workspace
        ws = workspace.current()
    return Path(ws.types_dir)


def type_dir(name: str, ws=None) -> Path:
    """The installed folder of imported type *name*; raises ``LookupError``."""
    d = types_dir(ws) / name_of(name)
    if not (d / MANIFEST).is_file():
        raise LookupError(f"no imported strategy type {name_of(name)!r} in {d.parent} "
                          f"(import it on the panel, or `atjte types install <folder>`)")
    return d


@dataclass
class InstalledType:
    name: str
    path: Path
    manifest: Manifest
    code_hash: str


def installed(ws=None) -> dict[str, InstalledType]:
    """Every valid imported type in the library, by name (a broken one is
    left out — :func:`load_manifest` on its folder says why)."""
    out = {}
    root = types_dir(ws)
    if not root.is_dir():
        return out
    for d in sorted(p for p in root.iterdir() if p.is_dir()):
        try:
            m = load_manifest(d)
        except ManifestError:
            continue
        if m.name == d.name:
            out[m.name] = InstalledType(m.name, d, m, code_hash(d))
    return out


def _skipped(p: Path) -> bool:
    return p.name in _SKIP_NAMES or p.name.endswith(_SKIP_SUFFIXES) or p.name.startswith(".")


#: a package's top-level folder of PRESETS it ships (``presets/*.json``,
#: :mod:`atjte.presets`): not code — left out of the code hash and of the
#: installed type; the panel's import copies them to the workspace's presets
PRESETS_DIR = "presets"


def _files(folder: Path) -> list[Path]:
    out = []
    for p in sorted(Path(folder).rglob("*")):
        rel = p.relative_to(folder)
        if any(_skipped(Path(part)) for part in rel.parts):
            continue
        if len(rel.parts) > 1 and rel.parts[0] == PRESETS_DIR:
            continue
        if p.is_file():
            out.append(p)
    return out


def code_hash(folder: Path) -> str:
    """SHA-256 over the package's files (relative path + bytes), so two
    copies of the same code hash alike wherever they sit."""
    h = hashlib.sha256()
    for p in _files(folder):
        h.update(p.relative_to(folder).as_posix().encode("utf-8") + b"\0")
        h.update(p.read_bytes() + b"\0")
    return h.hexdigest()


def _package_root(folder: Path) -> Path:
    """The folder holding ``strategy.json``: *folder* itself, or its one
    sub-folder (a zip of the folder rather than of its contents)."""
    if (folder / MANIFEST).is_file():
        return folder
    subs = [p for p in folder.iterdir() if p.is_dir() and not _skipped(p)]
    if len(subs) == 1 and (subs[0] / MANIFEST).is_file():
        return subs[0]
    raise ManifestError(f"no {MANIFEST} in {folder}")


def _extract(zip_path: Path, dest: Path) -> None:
    with zipfile.ZipFile(zip_path) as z:
        for info in z.infolist():
            target = (dest / info.filename).resolve()
            if not str(target).startswith(str(dest.resolve())):
                raise ManifestError(f"{zip_path.name}: {info.filename!r} points outside "
                                    f"the package")
        z.extractall(dest)


def inspect_package(src: Path) -> tuple[Manifest, str, Path, Optional[tempfile.TemporaryDirectory]]:
    """``(manifest, code_hash, package folder, tempdir)`` of the package at
    *src* (a folder or a zip) — nothing is installed. Checks every ``.py``
    file parses and the entry exists. The caller cleans *tempdir* (a zip's
    extraction) when done, or passes it to :func:`install`."""
    src = Path(src)
    tmp = None
    if src.is_file() and src.suffix.lower() == ".zip":
        tmp = tempfile.TemporaryDirectory(prefix="atjte_type_")
        try:
            _extract(src, Path(tmp.name))
            root = _package_root(Path(tmp.name))
        except Exception:
            tmp.cleanup()
            raise
    elif src.is_dir():
        root = _package_root(src)
    else:
        raise ManifestError(f"{src} is neither a folder nor a .zip")
    try:
        m = load_manifest(root)
        if not (root / m.entry).is_file():
            raise ManifestError(f"the entry {m.entry} is not in the package")
        for p in _files(root):
            if p.suffix == ".py":
                try:
                    ast.parse(p.read_text(encoding="utf-8"), filename=str(p))
                except SyntaxError as e:
                    raise ManifestError(f"{p.relative_to(root).as_posix()} line {e.lineno}: "
                                        f"{e.msg}") from None
    except Exception:
        if tmp is not None:
            tmp.cleanup()
        raise
    return m, code_hash(root), root, tmp


def install(src: Path, ws=None, *, replace: bool = False) -> InstalledType:
    """Copy the package at *src* (folder or zip) into the type library.
    An installed type of the same name is replaced only with *replace*
    (the old copy kept beside it as ``<name>.previous``); the new folder is
    written whole before the old one is moved, so a failed copy leaves the
    library as it was."""
    m, digest, root, tmp = inspect_package(Path(src))
    try:
        lib = types_dir(ws)
        lib.mkdir(parents=True, exist_ok=True)
        dest = lib / m.name
        if dest.exists() and not replace:
            raise ManifestError(f"a strategy type {m.name!r} is already installed — "
                                f"import it as an update to replace it")
        if dest.resolve() == root.resolve():
            return InstalledType(m.name, dest, m, digest)
        staged = lib / f".{m.name}.incoming"
        shutil.rmtree(staged, ignore_errors=True)
        staged.mkdir()
        for p in _files(root):
            t = staged / p.relative_to(root)
            t.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(p, t)
        if dest.exists():
            prev = lib / f"{m.name}.previous"
            shutil.rmtree(prev, ignore_errors=True)
            dest.rename(prev)
        staged.rename(dest)
        return InstalledType(m.name, dest, m, code_hash(dest))
    finally:
        if tmp is not None:
            tmp.cleanup()


# ── running ──────────────────────────────────────────────────────────────────

#: the manifest of the type this process runs (set by :func:`load_entry`;
#: the SDK bases read it — SIZE_SETTINGS, the label)
CURRENT: Optional[Manifest] = None


def load_entry(name: str, ws=None) -> tuple[Manifest, ModuleType]:
    """Import the entry module of installed type *name* (the strategy's
    settings must already be bound — :func:`atjte.runtime.bind_strategy`).
    The type folder goes on ``sys.path`` right AFTER the strategy folder,
    so ``import strategy_settings`` still finds the strategy's file and the
    type's helper modules import by name."""
    return load_entry_at(type_dir(name, ws))


def load_entry_at(d: Path) -> tuple[Manifest, ModuleType]:
    """:func:`load_entry` for the package at folder *d* (installed or not:
    the backtester runs a template from wherever it is)."""
    global CURRENT
    d = Path(d)
    m = load_manifest(d)
    s = str(d)
    while s in sys.path:
        sys.path.remove(s)
    sys.path.insert(1 if sys.path else 0, s)
    CURRENT = m
    mod_name = f"atjte_custom_{m.name}"
    spec = importlib.util.spec_from_file_location(mod_name, d / m.entry)
    if spec is None or spec.loader is None:
        raise ManifestError(f"cannot load {d / m.entry}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return m, mod


def main_of(m: Manifest, mod: ModuleType):
    """What runs the bot: the module's ``main()``, else the manifest's
    ``class`` (``Cls().run()``), else the one SDK bot class it defines."""
    main = getattr(mod, "main", None)
    if callable(main):
        return main
    cls = bot_class_of(m, mod)
    return lambda: cls().run()


def bot_class_of(m: Manifest, mod: ModuleType):
    """The bot class the module defines: the manifest's ``class``, else the
    one SDK bot class in it (raises :class:`ManifestError` when neither)."""
    cls = getattr(mod, m.cls, None) if m.cls else None
    if cls is None:
        bases = []
        for base_mod, base_name in (("atjte.sdk.cross_exchange", "CrossExchangeBot"),
                                    ("atjte.sdk.single_exchange", "SingleExchangeBot")):
            b = getattr(sys.modules.get(base_mod), base_name, None)
            if b is not None:
                bases.append(b)
        found = [v for v in vars(mod).values()
                 if isinstance(v, type) and v.__module__ == mod.__name__
                 and any(issubclass(v, b) for b in bases)]
        if len(found) == 1:
            cls = found[0]
    if cls is None:
        raise ManifestError(f"{m.entry} defines no main() and no single bot class "
                            f"(name it in strategy.json's \"class\")")
    return cls


# ── a new package ────────────────────────────────────────────────────────────
_NEW_CODE = {
    "single_exchange": '''"""{label}: a Single-Exchange strategy (atjte.sdk.single_exchange)."""
from __future__ import annotations

from atjte.sdk.single_exchange import SingleExchangeBot, setting

SIZE = float(setting("ORDER_SIZE_UNITS") or 0.0)


class {cls}(SingleExchangeBot):

    def quotes(self):
        """The orders that should rest now: self.quote(side, price, size)."""
        return []
''',
    "cross_exchange": '''"""{label}: a Cross-Exchange strategy (atjte.sdk.cross_exchange)."""
from __future__ import annotations

from atjte.sdk.cross_exchange import CrossExchangeBot


class {cls}(CrossExchangeBot):

    def orders(self):
        """The venue orders that should rest now (every fill is hedged)."""
        return []
''',
}


def new_package(parent: Path, name: str, base: str = "single_exchange", *, label: str = "",
                author: str = "", today: Optional[str] = None) -> Path:
    """``atjte types new``: a package folder ``<parent>/<name>/`` — a
    manifest with its METADATA filled in (version 0.1.0, created today, the
    author) and an entry module to write the logic in. Raises
    :class:`ManifestError` before anything is written."""
    if not _NAME_RE.match(name):
        raise ManifestError(f"name {name!r}: lower-case letters, digits and underscores, "
                            f"starting with a letter")
    if base not in BASES:
        raise ManifestError(f"base {base!r}: one of {', '.join(BASES)}")
    folder = Path(parent) / name
    if folder.exists():
        raise ManifestError(f"{folder} already exists")
    label = label or name.replace("_", " ").capitalize()
    cls = "".join(w.capitalize() for w in name.split("_")) + "Bot"
    if base == "cross_exchange":
        legs = {"venue": {"exchange": "hyperliquid", "symbol": "BTC/USDC:USDC",
                          "market_kind": "swap", "unit_label": "BTC"},
                "hedge": {"platform": "mt5", "symbol": "BTCUSD", "hedge_ratio": 1.0}}
    else:
        # no market, no gateway: the panel picks both; list some under
        # "supported" to allow ONLY those
        legs = {"venue": {"market_kind": "auto",
                          "supported": {"gateways": [], "symbols": []}}}
    manifest = {
        "format": FORMAT, "version": FORMAT_VERSION, "name": name, "label": label,
        "description": "", "base": base, "entry": f"{name}.py", "class": cls,
        "metadata": {"author": author.strip(), "version": "0.1.0",
                     "created": today or datetime.now().strftime("%Y-%m-%d"),
                     "tags": [], "requirements": []},
        "legs": legs,
        "inputs": [{"name": "ORDER_SIZE_UNITS", "label": "Order size (base units)",
                    "type": "number", "required": True, "min": 0, "size": True,
                    "category": "Exposure Settings"},
                   {"name": "MAX_POSITION_UNITS", "label": "Max position (base units)",
                    "type": "number", "required": True, "min": 0, "size": True,
                    "category": "Exposure Settings"},
                   {"name": "MAX_DAILY_LOSS_USD", "label": "Daily loss limit",
                    "type": "number", "required": True, "min": 0,
                    "category": "Risk Limits"}]}
    parse_manifest(manifest)                     # what it writes must load
    folder.mkdir(parents=True)
    (folder / MANIFEST).write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    (folder / f"{name}.py").write_text(_NEW_CODE[base].format(label=label, cls=cls),
                                        encoding="utf-8")
    return folder
