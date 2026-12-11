"""What the library SHIPS for building a strategy project: the engines'
default settings, the project-settings templates and the strategy types —
located inside the installed package, whether it is a source checkout, a
site-packages install or a frozen bundle.

A strategy PROJECT on disk is built from these (by the control panel's
"+ New strategy", by :func:`copy_strategy_type`, or by hand)::

    <workspace>/strategies/<project>/
        project_settings.py                  from project_settings_template(engine)
        strategies/<type>/<type>.py          the SHIM (shim_source): runs the library type
        strategies/<type>/strategy_settings_template.py   copied from the type
        strategies/<type>/strategy_settings.py            created on first start

The type modules themselves are never imported here: importing one binds
``strategy_settings`` (the engine's import-time contract), so a listing
reads the entry file's docstring with ``ast`` instead. That is also why the
entry files are package DATA as well as modules — a frozen bundle keeps
only bytecode for modules.
"""
from __future__ import annotations

import ast
import importlib
import shutil
from pathlib import Path
from typing import Optional

ENGINES = ("arb", "gamma", "single")
#: the engines whose types the control panel's catalogue ("+ New strategy")
#: offers when no engine is named: the gamma engine runs, but has no panel
#: dialog or strategy page yet (2026-11-24, phase 1)
LISTED_ENGINES = ("arb",)
#: ``ENGINE`` literals older projects carry, each read as the one engine.
#: ``perp`` / ``spot`` were the Kraken Futures / Kraken engines (merged into
#: one on 2026-09-13; the literal still names the exchange such a project
#: never states — :func:`atjte.engines.common.aliases.exchange_for`); ``ccxt``
#: was the one engine's name until 2026-10-17. ``atjte migrate`` rewrites
#: them to ``arb``.
LEGACY_ENGINES = {"perp": "arb", "spot": "arb", "ccxt": "arb"}
#: the engine module (the bot base class lives there) per engine
ENGINE_MODULES = {"arb": "atjte.engines.arb.arb_bot",
                  "gamma": "atjte.engines.gamma.gamma_bot",
                  # one venue, no hedge: its strategies are imported types
                  # (atjte.custom_types, base single_exchange)
                  "single": "atjte.engines.single.single_engine"}
#: what each engine trades — the crypto leg's exchange(s) (CCXT ids; None =
#: any exchange in :mod:`atjte.venues`)
ENGINE_VENUES = {"arb": None, "gamma": ("ibkr",), "single": None}
#: the project IDENTITY per engine — the settings with no engine default,
#: written into ``project_settings.py`` by whoever makes a project (the
#: exchange, the crypto-leg symbol, the MT5 symbol, the hedge magic)
IDENTITY_NAMES = {"arb": ("EXCHANGE_ID", "SYMBOL_VENUE", "SYMBOL_MT5", "MT5_MAGIC"),
                  "gamma": ("EXCHANGE_ID", "SIGNAL_SYMBOL", "OPTION_PREFIX", "SYMBOL_MT5",
                            "MT5_MAGIC"),
                  "single": ("EXCHANGE_ID", "SYMBOL_VENUE")}
#: the engine whose types get the bare key (``grid``); any other would be
#: prefixed (``<engine>_grid``) — the control panel's generator convention
GENERATOR_ENGINE = "arb"


def canonical_engine(literal: Optional[str]) -> Optional[str]:
    """The engine an ``ENGINE`` literal runs — itself, or the one a legacy
    literal (:data:`LEGACY_ENGINES`) now means; None when it is neither."""
    if not isinstance(literal, str):
        return None
    return literal if literal in ENGINES else LEGACY_ENGINES.get(literal)

_TYPE_LABELS: dict[str, tuple[str, str]] = {
    "grid": ("Grid",
             "A static two-sided inventory grid: buy every step down, take "
             "profit one step up, mirrored on the short side. Trades often in "
             "a range-bound spread."),
    "grid_futures": ("Grid-futures",
                   "The grid whose center follows a dated future's fair basis — "
                   "reference price × cost of carry (%/day) × days to expiry — "
                   "recomputed once a day; for a listed future (IBKR) against a "
                   "spot CFD. Perpetuals and dated futures only."),
    "grid_futures_spot": ("Grid-futures spot",
                          "The grid-futures grid on a SPOT pair: entries sized to the "
                          "free balance it spends, the carry off unless set (a spot "
                          "pair has no expiry). Spot pairs only."),
    "bollinger_ladder_spot": ("Bollinger ladder spot",
                              "The Bollinger ladder on a SPOT pair: long only, entries "
                              "sized to the free balance they spend. Spot pairs only."),
    "bollinger": ("Bollinger bands",
                  "Quotes off the rolling mean ± kσ of the spread, so the bands "
                  "widen and narrow with the spread's own volatility: one entry "
                  "band and one exit band, one clip at a time."),
    "bollinger_ladder": ("Bollinger ladder",
                         "The Bollinger bands in slices of the position cap: an entry "
                         "ladder scales in at deeper σ levels (half the cap at 1σ, "
                         "the rest at 2σ), an exit ladder scales out."),
    "bollinger_fair_basis": ("Bollinger Ladder - Fair Basis Filter",
                             "The Bollinger ladder kept on the right side of a dated future's fair basis (reference x cost of carry x days to convergence): longs enter only below it, shorts only above it, and exits wait while the spread is far from it."),
    "bollinger_smooth": ("Bollinger smooth (ladder)",
                         "Mean reversion of the 5-minute average of the spread: up to "
                         "three tranches at max(kσ, k × a floor) from its 120-minute "
                         "mean, all closed together back at the mean, executed as "
                         "market pairs."),
    "fixed": ("Fixed levels",
              "One buy resting at BUY_SPREAD and one sell at SELL_SPREAD, "
              "whatever the position — no ladder; each round trip captures the "
              "whole distance between the two levels."),
    "fixed_entry_exit": ("Fixed entry / exit",
                         "Each direction has its own entry level and its own exit "
                         "level (LONG_ENTRY / LONG_EXIT, SHORT_ENTRY / SHORT_EXIT "
                         "spread, USD); one direction held at a time — a short is "
                         "opened only from flat. An entry set to None switches "
                         "that direction off."),
}

#: a PRESET of a type: ``strategy_settings_template_<preset>.py`` beside the
#: type's own template — the same strategy with other defaults (the grid's
#: ``stock``: bps distances, levels in MT5 lots). Offered as its own entry
#: (key ``<kind>_<preset>``, ``preset`` set) and copied into a project as the
#: folder's ``strategy_settings_template.py``.
PRESET_PREFIX = "strategy_settings_template_"
#: ``(kind, preset) -> (label, blurb)``; an unlisted preset is labelled from
#: its file's docstring
_PRESET_LABELS: dict[tuple[str, str], tuple[str, str]] = {
    ("grid", "stock"): ("Grid — stocks & ETFs",
                        "The Grid with defaults for any stock or ETF: a 10 bp step "
                        "(basis points of the price), 2 levels of one hedge minimum "
                        "lot each, entries only while the step covers 2 hedge "
                        "spreads, quoting inside the US cash session."),
}


def presets(type_folder: Path) -> list[str]:
    """The preset names of one type folder, sorted (``['stock']``)."""
    try:
        return sorted(p.stem[len(PRESET_PREFIX):] for p in Path(type_folder).iterdir()
                      if p.is_file() and p.suffix == ".py"
                      and p.stem.startswith(PRESET_PREFIX) and len(p.stem) > len(PRESET_PREFIX))
    except OSError:
        return []


def add_presets(out: dict[str, dict]) -> dict[str, dict]:
    """*out* (a :func:`strategy_types` result) with each type's presets
    after it: ``<key>_<preset>`` = the type's entry plus ``preset`` and its
    own label / blurb. The base types stay first, so a lookup by folder
    (``dir``) finds the type itself."""
    res: dict[str, dict] = {}
    for key, t in out.items():
        res[key] = t
    for key, t in out.items():
        for name in presets(t["path"]):
            label, blurb = _PRESET_LABELS.get(
                (t["kind"], name),
                (f"{t['label']} — {name.replace('_', ' ')}",
                 _first_sentence(Path(t["path"]) / f"{PRESET_PREFIX}{name}.py")))
            res[f"{key}_{name}"] = {**t, "label": label, "blurb": blurb, "preset": name}
    return res


_RUNTIME_FILES = {"bot_state.json", "position_state.json", "stop.signal",
                  "spread_1s.json", "fill_marks.csv", "strategy_settings.py"}
_RUNTIME_DIRS = {"__pycache__", "logs", "data", ".pytest_cache"}


def _package_dir(name: str) -> Path:
    """The folder of an importable package (its ``__init__`` is docstring-only
    for every package used here, so importing it binds nothing)."""
    mod = importlib.import_module(name)
    return Path(mod.__file__).resolve().parent


def _check_engine(engine: str) -> str:
    canon = canonical_engine(engine)
    if canon is None:
        raise ValueError(f"unknown engine {engine!r}: one of {ENGINES}")
    return canon


# ── engines ──────────────────────────────────────────────────────────────────

def engine_dir(engine: str) -> Path:
    return _package_dir(f"atjte.engines.{_check_engine(engine)}")


def engine_settings_file(engine: str) -> Path:
    """The engine defaults (``base_settings.py``) — the first settings layer
    (legacy spellings read through ``atjte.engines.common.aliases``)."""
    return engine_dir(engine) / "base_settings.py"


def project_settings_template(engine: str) -> Path:
    """What a new project's ``project_settings.py`` is copied from."""
    return engine_dir(engine) / "project_settings_template.py"


def engine_module_name(engine: str) -> str:
    return ENGINE_MODULES[_check_engine(engine)]


# ── strategy types ───────────────────────────────────────────────────────────

def strategy_types_dir(engine: str) -> Path:
    return _package_dir(f"atjte.strategy_types.{_check_engine(engine)}")


def _first_sentence(path: Path) -> str:
    try:
        doc = ast.get_docstring(ast.parse(path.read_text(encoding="utf-8"))) or ""
    except (OSError, SyntaxError, ValueError):
        return ""
    return doc.split(". ")[0].replace("\n", " ").strip()


def strategy_types(engine: Optional[str] = None,
                   generator_engine: str = GENERATOR_ENGINE) -> dict[str, dict]:
    """The strategy types the library offers: ``{key: {dir, entry, label,
    blurb, path, engine, kind}}`` for every ``strategy_types/<engine>/<name>/``
    holding ``<name>.py`` and a ``strategy_settings_template.py``. ``kind``
    is the folder name minus its ``_bot`` suffix (``grid``, ``bollinger``);
    ``key`` is the kind for *generator_engine* and engine-prefixed for any
    other. *engine* narrows the result to one engine."""
    engine = None if engine is None else _check_engine(engine)
    out: dict[str, dict] = {}
    for eng in (ENGINES if engine is not None else LISTED_ENGINES):
        if engine is not None and eng != engine:
            continue
        try:
            folder = strategy_types_dir(eng)
            dirs = sorted(p for p in folder.iterdir() if p.is_dir())
        except (ImportError, OSError):
            continue
        for t in dirs:
            entry = t / f"{t.name}.py"
            if not entry.is_file() or not (t / "strategy_settings_template.py").is_file():
                continue
            kind = t.name[:-4] if t.name.endswith("_bot") else t.name
            key = kind if eng == generator_engine else f"{eng}_{kind}"
            label, blurb = _TYPE_LABELS.get(
                kind, (kind.replace("_", " ").capitalize(), _first_sentence(entry)))
            if eng != generator_engine:
                label = f"{label} ({eng})"
            out[key] = {"dir": t.name, "entry": entry.name, "label": label,
                        "blurb": blurb, "path": t, "engine": eng, "kind": kind}
    return add_presets(out)


def type_dir(engine: str, type_name: str) -> Path:
    """The library folder of one type; raises ``LookupError`` if absent."""
    d = strategy_types_dir(engine) / type_name
    if not (d / f"{type_name}.py").is_file():
        raise LookupError(f"no strategy type {type_name!r} for the {engine} engine "
                          f"(have: {sorted(p.name for p in strategy_types_dir(engine).iterdir() if (p / f'{p.name}.py').is_file())})")
    return d


# ── the shim ─────────────────────────────────────────────────────────────────

SHIM_MARKER = "from atjte.runtime import run_strategy"


def shim_source(type_name: str, engine: Optional[str] = None) -> str:
    """The ~10-line entry point written into ``<project>/strategies/<type>/``.
    It carries NO logic: the strategy is ``atjte.strategy_types.<engine>.<type>``
    and the engine binds THIS folder's ``strategy_settings.py`` and
    ``../../project_settings.py`` when it runs."""
    where = (f"atjte.strategy_types.{_check_engine(engine)}.{type_name}" if engine
             else f"the atjte library ({type_name})")
    return (
        f'"""{type_name} — this project\'s copy of the strategy type.\n'
        f'\n'
        f'The quoting logic lives in {where}; this file only names the\n'
        f'strategy folder to run. Its settings are strategy_settings.py beside it\n'
        f'(created from strategy_settings_template.py on first start) and the\n'
        f'project\'s project_settings.py two levels up.\n'
        f'\n'
        f'Run:  python -m atjte bot <this folder>      (or: python {type_name}.py)\n'
        f'"""\n'
        f'from pathlib import Path\n'
        f'\n'
        f'{SHIM_MARKER}\n'
        f'\n'
        f'if __name__ == "__main__":\n'
        f'    raise SystemExit(run_strategy(Path(__file__).resolve().parent))\n'
    )


def is_shim(text: str) -> bool:
    return SHIM_MARKER in text


def copy_strategy_type(engine: str, type_name: str, dest: Path, *,
                       overwrite: bool = False, src: Optional[Path] = None,
                       preset: Optional[str] = None) -> Path:
    """Materialise one type into ``<dest>`` (a project's ``strategies/<type>/``
    folder, created if needed): the shim as ``<type>.py`` plus every
    non-runtime file of the type folder (the settings template, extra
    modules), never state files or a live ``strategy_settings.py``. Returns
    *dest*. An existing entry or template is left alone unless *overwrite*.
    *src* names a type folder outside the library (a caller's own copy of a
    type); the library's folder is used when it is None. *preset* copies
    ``strategy_settings_template_<preset>.py`` as the folder's
    ``strategy_settings_template.py``; preset files are never copied as
    themselves."""
    src = type_dir(engine, type_name) if src is None else Path(src)
    preset_file = None
    if preset:
        preset_file = src / f"{PRESET_PREFIX}{preset}.py"
        if not preset_file.is_file():
            raise LookupError(f"{type_name} has no preset {preset!r} "
                              f"(have: {presets(src)})")
    dest = Path(dest)
    dest.mkdir(parents=True, exist_ok=True)
    for p in sorted(src.iterdir()):
        if p.name in _RUNTIME_FILES or p.name in _RUNTIME_DIRS or p.name == "__init__.py":
            continue
        if p.is_dir() or p.stem.startswith(PRESET_PREFIX):
            continue
        target = dest / p.name
        if p.name == f"{type_name}.py":
            if overwrite or not target.exists():
                target.write_text(shim_source(type_name, engine), encoding="utf-8")
            continue
        if p.name == "strategy_settings_template.py" and preset_file is not None:
            p = preset_file
        if overwrite or not target.exists():
            shutil.copyfile(p, target)
    return dest
