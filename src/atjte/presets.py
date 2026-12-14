"""Saved STRATEGIES (internally "presets"): a saved set of settings for
one template. The panel calls them Strategies (2026-12-11: the user's
word); the code, the files and the folders keep "preset" so they never
clash with a running strategy (a project).

Three layers (2026-12-10):

- a TEMPLATE is a strategy type's package — code + ``strategy.json``, its
  inputs with defaults, no symbol, no gateway (:mod:`atjte.custom_types`);
- a PRESET (this module) is ONE file of settings for one template, and
  optionally the market they were made for (exchange, symbol, market kind)
  — never a gateway, an account, a magic, the LIVE / DRY state, a position
  or a report: what it holds makes sense on another machine;
- a STRATEGY is a running instance on Main (a project): its gateway, its
  account, its state.

A strategy made from a preset is a COPY: the project records the preset's
name (``PRESET``), and editing the preset later changes nothing there.

The file, ``<workspace>/presets/<template>/<preset>.json``::

    {"format": "atjte-strategy-preset", "version": 1,
     "name": "xaut_tight_5bp",
     "template": {"name": "grid_single", "version": "1.2", "code_hash": "…"},
     "market": {"exchange": "hyperliquid", "symbol": "XAUT/USDC:USDC",
                "market_kind": "swap"},            # optional
     "inputs": {"GRID_STEP": 5, "MAX_POSITION_UNITS": 2.0},
     "metadata": {"notes": "", "created": "2026-12-10", "from": "xaut_grid"}}

Moving them (2026-12-11): :func:`export` writes one to a file anyone can
import; :func:`bundle` zips a template WITH its presets — a package whose
``presets/`` folder holds them (left out of its code hash,
``custom_types.PRESETS_DIR``) — and :func:`import_shipped` copies such a
folder's presets into the workspace when the package is imported (a name
the workspace has already keeps the workspace's own). Exports go to
``<workspace>/exports/`` (:func:`exports_dir`).

Its inputs are checked against the INSTALLED template when used
(:func:`check_inputs`), never trusted as they are: one the template no
longer has is dropped with a warning, one it lacks runs the template's
default, an invalid value refuses the preset. ``template.code_hash`` is a
label: a preset saved on older code still loads, and says so.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any, Iterable, Optional

from . import custom_types as ct

FORMAT = "atjte-strategy-preset"
FORMAT_VERSION = 1
FOLDER = "presets"
SUFFIX = ".json"
_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{1,47}$")
NOTES_MAX = 400
#: settings a preset never carries: the machine's routing and the run mode
NEVER = ct.RESERVED_INPUTS | {"ACCOUNT", "SAVED_STRATEGY", "GATEWAY"}
_JSON_SCALARS = (str, int, float, bool, type(None))


class PresetError(ValueError):
    """A preset that cannot be read, saved or used — the message says why."""


class PresetExists(PresetError):
    """The workspace has a preset of that template and name already."""

    def __init__(self, p: "Preset") -> None:
        super().__init__(f"{p.template} already has a saved strategy named {p.name}")
        self.preset = p


@dataclass
class Preset:
    name: str
    template: str
    inputs: dict
    template_version: str = ""
    code_hash: str = ""
    #: ``{exchange, symbol, market_kind}`` (any may be ""), or {} for none
    market: dict = field(default_factory=dict)
    notes: str = ""
    created: str = ""
    source: str = ""                 # the strategy it was saved from
    path: Optional[Path] = None

    @property
    def symbol(self) -> str:
        return str(self.market.get("symbol") or "")

    @property
    def market_text(self) -> str:
        if not self.symbol:
            return "any market"
        ex = str(self.market.get("exchange") or "")
        return f"{self.symbol} on {ex}" if ex else self.symbol


def name_error(name: str) -> Optional[str]:
    if not _NAME_RE.match(name or ""):
        return ("2-48 characters: lower-case letters, digits and _, "
                "starting with a letter")
    return None


def slugify(text: str) -> str:
    s = re.sub(r"[^a-z0-9_]+", "_", str(text or "").lower()).strip("_")
    if s and not s[0].isalpha():
        s = "p_" + s
    return s[:48]


def _value_ok(v: Any) -> bool:
    if isinstance(v, (list, tuple)):
        return all(isinstance(x, _JSON_SCALARS) and not isinstance(x, (list, tuple)) for x in v)
    return isinstance(v, _JSON_SCALARS)


# ── the file ────────────────────────────────────────────────────────────────
def parse(raw: Any, path: Optional[Path] = None) -> Preset:
    """A :class:`Preset` from the file's JSON. Raises :class:`PresetError`."""
    if not isinstance(raw, dict) or raw.get("format") != FORMAT:
        raise PresetError(f"not a saved strategy (format {FORMAT!r} expected)")
    ver = raw.get("version", 1)
    if not isinstance(ver, int) or ver > FORMAT_VERSION:
        raise PresetError(f"saved strategy format version {ver!r}: this atjte reads up to "
                          f"{FORMAT_VERSION}")
    name = str(raw.get("name") or "")
    if name_error(name):
        raise PresetError(f"name {name!r}: {name_error(name)}")
    tpl = raw.get("template")
    if not isinstance(tpl, dict) or not tpl.get("name"):
        raise PresetError("the saved strategy names no template")
    inputs = raw.get("inputs") or {}
    if not isinstance(inputs, dict):
        raise PresetError("'inputs' must be an object of NAME: value")
    for k, v in inputs.items():
        if not isinstance(k, str) or not re.match(r"^[A-Z][A-Z0-9_]{0,63}$", k):
            raise PresetError(f"input name {k!r}: upper-case letters, digits and _")
        if k in NEVER:
            raise PresetError(f"{k} is not a saved setting (it belongs to the strategy "
                              f"on this machine)")
        if not _value_ok(v):
            raise PresetError(f"{k}: a number, text, true / false, null or a list of those")
    market = raw.get("market") or {}
    if not isinstance(market, dict):
        raise PresetError("'market' must be an object")
    market = {k: str(market.get(k) or "") for k in ("exchange", "symbol", "market_kind")
              if market.get(k)}
    meta = raw.get("metadata") or {}
    if not isinstance(meta, dict):
        meta = {}
    return Preset(name=name, template=str(tpl["name"]), inputs=dict(inputs),
                  template_version=str(tpl.get("version") or ""),
                  code_hash=str(tpl.get("code_hash") or ""), market=market,
                  notes=str(meta.get("notes") or "")[:NOTES_MAX],
                  created=str(meta.get("created") or ""), source=str(meta.get("from") or ""),
                  path=path)


def to_json(p: Preset) -> dict:
    out: dict = {"format": FORMAT, "version": FORMAT_VERSION, "name": p.name,
                 "template": {"name": p.template, "version": p.template_version,
                              "code_hash": p.code_hash}}
    if p.symbol:
        out["market"] = {k: v for k, v in p.market.items() if v}
    out["inputs"] = dict(p.inputs)
    out["metadata"] = {k: v for k, v in (("notes", p.notes), ("created", p.created),
                                         ("from", p.source)) if v}
    return out


def load(path: Path) -> Preset:
    path = Path(path)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except OSError as e:
        raise PresetError(f"cannot read {path.name}: {e}") from e
    except ValueError as e:
        raise PresetError(f"{path.name} is not valid JSON: {e}") from e
    return parse(raw, path)


# ── the workspace's presets ─────────────────────────────────────────────────
def presets_dir(ws) -> Path:
    return Path(ws.root) / FOLDER


def preset_path(ws, template: str, name: str) -> Path:
    return presets_dir(ws) / template / f"{name}{SUFFIX}"


def list_presets(ws, template: Optional[str] = None) -> list[Preset]:
    """The workspace's presets (of *template* only, when given), by
    template then name; a file that does not parse is left out."""
    root = presets_dir(ws)
    folders: Iterable[Path]
    if template:
        folders = [root / template]
    else:
        try:
            folders = sorted(p for p in root.iterdir() if p.is_dir())
        except OSError:
            return []
    out = []
    for folder in folders:
        try:
            files = sorted(folder.glob(f"*{SUFFIX}"))
        except OSError:
            continue
        if folder.name.startswith(("_", ".")):
            continue
        for f in files:
            try:
                p = load(f)
            except PresetError:
                continue
            if p.template == folder.name:
                out.append(p)
    return out


def find(ws, template: str, name: str) -> Optional[Preset]:
    f = preset_path(ws, template, name)
    if not f.is_file():
        return None
    return load(f)


def save(ws, p: Preset, *, replace: bool = False) -> Path:
    """Write *p* to ``<ws>/presets/<template>/<name>.json``; returns the
    file. Raises :class:`PresetError` when the name is taken (unless
    *replace*) or the preset does not parse back."""
    err = name_error(p.name)
    if err:
        raise PresetError(f"name {p.name!r}: {err}")
    dest = preset_path(ws, p.template, p.name)
    if dest.exists() and not replace:
        raise PresetExists(p)
    raw = to_json(p)
    parse(raw)                                   # what is written reads back
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(".tmp")
    tmp.write_text(json.dumps(raw, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    tmp.replace(dest)
    p.path = dest
    return dest


REMOVED = "_removed"


def remove(ws, template: str, name: str) -> Path:
    """Take the preset off the list: its file MOVED to
    ``presets/_removed/<template>/`` (a timestamp added when that name is
    there already); returns where it went."""
    import shutil
    import time
    f = preset_path(ws, template, name)
    if not f.is_file():
        raise PresetError(f"{template} has no saved strategy named {name}")
    dest = presets_dir(ws) / REMOVED / template / f.name
    if dest.exists():
        dest = dest.with_name(f"{name}_{time.strftime('%Y%m%d_%H%M%S')}{SUFFIX}")
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(f), str(dest))
    return dest


def rename(ws, template: str, name: str, new: str) -> Preset:
    """The preset *name* of *template* renamed *new* (its file and its own
    ``name``). Strategies made from it keep the name they recorded."""
    err = name_error(new)
    if err:
        raise PresetError(f"name {new!r}: {err}")
    p = find(ws, template, name)
    if p is None:
        raise PresetError(f"{template} has no saved strategy named {name}")
    if new == name:
        return p
    if preset_path(ws, template, new).exists():
        raise PresetError(f"{template} already has a saved strategy named {new}")
    old_file = p.path
    p.name = new
    save(ws, p)
    old_file.unlink()
    return p


# ── using one ───────────────────────────────────────────────────────────────
def specs_of(m: ct.Manifest, extra: Iterable[ct.Input] = ()) -> dict[str, ct.Input]:
    """``{NAME: spec}`` a preset of *m* may set: the template's inputs, then
    *extra* (the engine's own settings — its risk limits) it does not
    declare itself."""
    out = {i.name: i for i in m.inputs}
    for spec in extra:
        out.setdefault(spec.name, spec)
    return out


def check_inputs(p: Preset, m: ct.Manifest,
                 extra: Iterable[ct.Input] = ()) -> tuple[dict, list[str]]:
    """``(values, warnings)``: the preset's values *m* (+ *extra*) knows,
    each checked like the settings form checks it. A name the template no
    longer has is dropped with a warning; an invalid value raises
    :class:`PresetError` (nothing is applied)."""
    if p.template != m.name:
        raise PresetError(f"the saved strategy {p.name} is for {p.template}, not {m.name}")
    specs = specs_of(m, extra)
    values, warnings, bad = {}, [], []
    for k, v in p.inputs.items():
        spec = specs.get(k)
        if spec is None:
            warnings.append(f"{k}: not a setting of {m.name} any more, left out")
            continue
        if v is None and not spec.optional:
            continue                     # unset: the strategy asks for it
        err = ct.input_error(spec, v)
        if err:
            bad.append(f"{k} = {v!r}: {err}")
            continue
        values[k] = v
    if bad:
        raise PresetError(f"the saved strategy {p.name} does not fit {m.name}: " + "; ".join(bad))
    return values, warnings


def code_note(p: Preset, current_hash: str) -> str:
    """'' or a line saying the preset was saved on other code."""
    if p.code_hash and current_hash and p.code_hash != current_hash:
        v = f" {p.template_version}" if p.template_version else ""
        return f"saved on older code of {p.template}{v} ({p.code_hash[:12]})"
    return ""


def build(name: str, m: ct.Manifest, code_hash: str, values: dict, *,
          market: Optional[dict] = None, notes: str = "", source: str = "",
          extra: Iterable[ct.Input] = ()) -> Preset:
    """A preset of *m* from a strategy's resolved *values*: its inputs and
    the *extra* settings it sets, nothing else."""
    specs = specs_of(m, extra)
    inputs = {k: (list(v) if isinstance(v, tuple) else v)
              for k, v in values.items() if k in specs and k not in NEVER}
    return Preset(name=name, template=m.name, inputs=inputs,
                  template_version=m.metadata.version, code_hash=code_hash,
                  market={k: v for k, v in (market or {}).items() if v},
                  notes=" ".join(str(notes or "").split())[:NOTES_MAX],
                  created=date.today().isoformat(), source=source)


# ── moving presets: export, bundle, import ──────────────────────────────────
EXPORTS = "exports"


def exports_dir(ws) -> Path:
    return Path(ws.root) / EXPORTS


def export(p: Preset, dest_dir: Path) -> Path:
    """The preset as ``<dest_dir>/<name>.json`` (replaced if there)."""
    dest_dir = Path(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / f"{p.name}{SUFFIX}"
    dest.write_text(json.dumps(to_json(p), indent=2, ensure_ascii=False) + "\n",
                    encoding="utf-8")
    return dest


def bundle(ws, package: Path, dest_dir: Path) -> tuple[Path, int]:
    """``(zip, how many presets)``: the template at *package* (its files,
    as the code hash counts them) with the workspace's presets of it in its
    ``presets/`` folder, as ``<dest_dir>/<template>.zip`` (one top folder,
    the template's name — what an import reads)."""
    import zipfile
    m = ct.load_manifest(package)
    own = list_presets(ws, m.name)
    dest_dir = Path(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / f"{m.name}.zip"
    tmp = dest.with_suffix(".zip.tmp")
    with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as z:
        for f in ct._files(package):
            z.write(f, f"{m.name}/{f.relative_to(package).as_posix()}")
        for p in own:
            z.writestr(f"{m.name}/{ct.PRESETS_DIR}/{p.name}{SUFFIX}",
                       json.dumps(to_json(p), indent=2, ensure_ascii=False) + "\n")
    tmp.replace(dest)
    return dest, len(own)


def shipped(package: Path) -> list[Preset]:
    """The presets a package folder ships (``presets/*.json``) that parse."""
    out = []
    folder = Path(package) / ct.PRESETS_DIR
    try:
        files = sorted(folder.glob(f"*{SUFFIX}"))
    except OSError:
        return out
    for f in files:
        try:
            out.append(load(f))
        except PresetError:
            continue
    return out


def import_shipped(ws, package: Path, template: str) -> list[str]:
    """Copy the presets *package* ships into the workspace's presets of
    *template*: a new name added, the same content skipped, a name the
    workspace has with OTHER settings kept as the workspace's. Returns a
    line per preset (added, kept, or why it was left out)."""
    notes = []
    folder = Path(package) / ct.PRESETS_DIR
    if not folder.is_dir():
        return notes
    for f in sorted(folder.glob(f"*{SUFFIX}")):
        try:
            p = load(f)
        except PresetError as e:
            notes.append(f"{f.name}: {e}")
            continue
        if p.template != template:
            notes.append(f"{p.name}: a strategy of {p.template}, not {template} — left out")
            continue
        have = find(ws, template, p.name)
        if have is not None:
            if to_json(have) != to_json(p):
                notes.append(f"{p.name}: the workspace has its own strategy of that name — "
                             f"kept")
            continue
        save(ws, p)
        notes.append(f"{p.name}: added")
    return notes


def read_file(src: Path) -> Preset:
    """A preset file anywhere (to import): parsed, its path kept."""
    return load(Path(src))


def import_file(ws, src: Path, *, replace: bool = False) -> Preset:
    """Copy the preset file *src* into the workspace's presets of its
    template. Raises :class:`PresetExists` when that name is taken (unless
    *replace*), :class:`PresetError` for a file that is not a preset."""
    p = read_file(src)
    p.path = None
    save(ws, p, replace=replace)
    return p


def is_preset_file(path: Path) -> bool:
    """A ``.json`` holding a preset (a cheap look: small files only)."""
    path = Path(path)
    try:
        if path.suffix.lower() != SUFFIX or path.stat().st_size > 256 * 1024:
            return False
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return isinstance(raw, dict) and raw.get("format") == FORMAT

