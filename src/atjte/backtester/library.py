"""The templates a backtest can run, and the way a backtest goes BACK to the
Strategy Panel.

Where templates come from (one name each, the first found wins):

1. the workspace's PACKAGES (``<workspace>/packages/``): the Strategy
   Panel's Templates tab — what was imported there is backtested here;
2. the workspace's INSTALLED types (``<workspace>/strategy_types/``): what
   its strategies run;
3. the backtester's BUILT-IN templates (``atjte/backtester/templates/``)
   and atjte's sample Single-Exchange types.

Only Single-Exchange templates run here (:mod:`.harness`); a
Cross-Exchange one is listed, marked, and refused.

TO THE STRATEGY PANEL (:func:`to_panel`): the template is copied into the
workspace's ``packages/`` when it is not there yet (a built-in one), and
the backtest's settings — the template's inputs and the engine's limits it
ran with, and its market as a hint — are saved as a PRESET
(:mod:`atjte.presets`). The panel's "New Strategy" menu then lists the
template with that preset; a strategy added from it starts in DRY RUN on a
gateway the user picks. Nothing here starts a bot, picks a gateway or sets
LIVE_TRADING.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from .. import custom_types as ct
from .. import presets

HERE = Path(__file__).resolve().parent
BUILTIN_DIR = HERE / "templates"
SAMPLES_DIR = Path(ct.__file__).resolve().parent / "samples" / "strategy_types"
SOURCES = ("package", "installed", "builtin")
PACKAGES = "packages"


@dataclass
class Template:
    name: str
    label: str
    source: str                   # package | installed | builtin
    path: Path
    manifest: Optional[ct.Manifest] = None
    code_hash: str = ""
    error: str = ""

    @property
    def runnable(self) -> bool:
        return self.manifest is not None and self.manifest.base == "single_exchange"

    @property
    def why_not(self) -> str:
        if self.manifest is None:
            return self.error or "does not load"
        if self.manifest.base != "single_exchange":
            return "a Cross-Exchange template: the backtester runs Single-Exchange ones"
        return ""

    def summary(self) -> dict:
        m = self.manifest
        return {"name": self.name, "label": self.label, "source": self.source,
                "base": m.base if m else None, "runnable": self.runnable,
                "why_not": self.why_not or None,
                "version": m.metadata.version if m else None,
                "description": (m.description if m else "")[:300]}

    def inputs(self) -> list[dict]:
        out = []
        for i in (self.manifest.inputs if self.manifest else []):
            d = {"name": i.name, "type": i.type, "label": i.text_label}
            if i.has_default:
                d["default"] = i.default
            if i.required:
                d["required"] = True
            if i.minimum is not None:
                d["min"] = i.minimum
            if i.maximum is not None:
                d["max"] = i.maximum
            if i.choices:
                d["choices"] = list(i.choices)
            if i.help:
                d["help"] = i.help
            out.append(d)
        return out


def _load(path: Path, source: str) -> Template:
    try:
        m = ct.load_manifest(path)
        return Template(m.name, m.label, source, path, m, ct.code_hash(path))
    except Exception as e:                                   # noqa: BLE001
        return Template(path.name, path.name, source, path, None, "", str(e))


def packages_dir(ws) -> Path:
    return Path(ws.root) / PACKAGES


def _folders(root: Path, recursive: bool) -> list[Path]:
    if not root.is_dir():
        return []
    if recursive:
        found = sorted(p.parent for p in root.rglob(ct.MANIFEST)
                       if "_removed" not in p.parts and ct.PRESETS_DIR not in p.parts)
    else:
        found = sorted(d for d in root.iterdir() if (d / ct.MANIFEST).is_file())
    return found


def templates(ws=None) -> list[Template]:
    """Every template, by source order then name (one per name)."""
    out: dict[str, Template] = {}
    roots = []
    if ws is not None:
        roots.append((packages_dir(ws), "package", True))
        roots.append((ct.types_dir(ws), "installed", False))
    roots += [(BUILTIN_DIR, "builtin", False), (SAMPLES_DIR, "builtin", False)]
    for root, source, rec in roots:
        for d in _folders(root, rec):
            t = _load(d, source)
            out.setdefault(t.name, t)
    return sorted(out.values(), key=lambda t: (SOURCES.index(t.source), t.name))


def find(ws, name: str) -> Optional[Template]:
    name = (name or "").strip()
    for t in templates(ws):
        if t.name == name or t.label.lower() == name.lower():
            return t
    return None


# ── to the Strategy Panel ────────────────────────────────────────────────────
def engine_specs() -> tuple:
    """The engine settings a preset may carry besides the template's inputs
    (the panel's own list, its risk limits)."""
    try:
        from ..panel.data import ENGINE_SPECS
        return ENGINE_SPECS
    except Exception:                                        # noqa: BLE001
        return ()


def to_panel(ws, t: Template, values: dict, *, preset_name: str, market: Optional[dict] = None,
             notes: str = "", source: str = "", replace: bool = False) -> dict:
    """Put template *t* in the workspace's packages (when it is not there)
    and save *values* as a preset of it. Returns what was done."""
    if t.manifest is None:
        raise ct.ManifestError(t.why_not)
    err = presets.name_error(preset_name)
    if err:
        raise presets.PresetError(err)
    from ..panel import package_import
    copied = False
    dest = package_import.find_named(ws, t.name)
    if dest is None:
        dest, _ = package_import.add_to_workspace(ws, t.path)
        copied = True
    elif ct.code_hash(dest) != t.code_hash:
        raise ct.ManifestError(
            f"the workspace's package {t.name} has other code than the one backtested "
            f"({dest}): backtest that one, or rename this template")
    p = presets.build(preset_name, t.manifest, t.code_hash, values, market=market or {},
                      notes=notes, source=source, extra=engine_specs())
    path = presets.save(ws, p, replace=replace)
    return {"template": t.name, "package": str(dest), "copied": copied,
            "preset": p.name, "preset_file": str(path), "inputs": p.inputs,
            "market": p.market}
