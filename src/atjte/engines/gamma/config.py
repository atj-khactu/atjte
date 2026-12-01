"""The gamma engine's settings, in three layers (the later winning): the
engine defaults (``base_settings``), the project's ``project_settings.py``
and the strategy's ``strategy_settings.py`` — both loaded BY PATH, so the
engine needs no import-time binding and tests build a :class:`Settings`
from plain dicts."""
from __future__ import annotations

import importlib.util
from pathlib import Path
from typing import Any, Optional

from . import base_settings as _base

#: project identity: no engine default
IDENTITY_NAMES = ("EXCHANGE_ID", "SIGNAL_SYMBOL", "OPTION_PREFIX", "SYMBOL_MT5", "MT5_MAGIC")
DEFAULTS = {n: getattr(_base, n) for n in dir(_base) if n.isupper()}


class SettingsError(RuntimeError):
    pass


def _module_dict(path: Path) -> dict:
    spec = importlib.util.spec_from_file_location(f"_gamma_{path.stem}", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return {n: getattr(mod, n) for n in dir(mod) if n.isupper()}


def _check_ladder(name: str, ladder) -> None:
    ok = (isinstance(ladder, (list, tuple)) and len(ladder) >= 1
          and all(isinstance(s, (list, tuple)) and len(s) == 2
                  and isinstance(s[0], (int, float)) and 0.0 < s[0] <= 1.0
                  and isinstance(s[1], (int, float)) and s[1] >= 0.0 for s in ladder))
    if ok:
        fr = [s[0] for s in ladder]
        ok = all(b > a for a, b in zip(fr, fr[1:])) and abs(fr[-1] - 1.0) < 1e-9
    if not ok:
        raise SettingsError(f"{name} must be [(fraction, sigma_mult), ...] with fractions "
                            f"strictly rising to 1.0 — got {ladder!r}")


class Settings:
    """Attribute access over the merged layers; ``overrides`` = the engine
    defaults the project or strategy redefined (the banner lists them)."""

    def __init__(self, project: dict, strategy: dict, *,
                 strategy_dir: Optional[Path] = None) -> None:
        self._v = {**DEFAULTS, **project, **strategy}
        self.strategy_dir = Path(strategy_dir) if strategy_dir else None
        self.overrides = sorted(n for n in DEFAULTS
                                if n not in IDENTITY_NAMES and n in {**project, **strategy}
                                and {**project, **strategy}[n] != DEFAULTS[n])
        self._validate()

    def __getattr__(self, name: str) -> Any:
        try:
            return self.__dict__["_v"][name]
        except KeyError:
            raise AttributeError(name) from None

    def get(self, name: str, default: Any = None) -> Any:
        return self._v.get(name, default)

    def _validate(self) -> None:
        missing = [n for n in IDENTITY_NAMES if not self._v.get(n)]
        if missing:
            raise SettingsError(f"project_settings.py must define {', '.join(missing)} "
                                f"(gamma project identity, no engine default)")
        if str(self.EXCHANGE_ID) != "ibkr":
            raise SettingsError(f"EXCHANGE_ID {self.EXCHANGE_ID!r}: the gamma engine trades "
                                f"options through the IBKR gateway only ('ibkr')")
        if not isinstance(self.MT5_MAGIC, int) or self.MT5_MAGIC <= 0:
            raise SettingsError(f"MT5_MAGIC must be a whole number > 0 — got {self.MT5_MAGIC!r}")
        if self.CARRY_ANNUAL_PCT is None:
            raise SettingsError("CARRY_ANNUAL_PCT is required: the fair basis = the MT5 "
                                "reference x CARRY_ANNUAL_PCT/100 x days to convergence / 365")
        for n in ("BB_ENTRY_LADDER", "BB_EXIT_LADDER"):
            _check_ladder(n, self._v[n])
        for n in ("MAX_LONG_CONTRACTS", "MAX_SHORT_CONTRACTS"):
            v = self._v[n]
            if isinstance(v, bool) or not isinstance(v, (int, float)) or v < 0:
                raise SettingsError(f"{n} must be a number >= 0 — got {v!r}")
        for n in ("CLIP_CONTRACTS", "DELTA_BAND_OZ", "HEDGE_RATIO", "BB_PERIOD_MIN",
                  "OPT_REPRICE_S", "MAX_HEDGE_LOTS", "SIGNAL_WINDOW_S", "LOOP_S"):
            v = self._v[n]
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not v > 0:
                raise SettingsError(f"{n} must be a number > 0 — got {v!r}")
        for cap_name in ("MAX_LONG_CONTRACTS", "MAX_SHORT_CONTRACTS"):
            cap = float(self._v[cap_name])
            if cap <= 0:
                continue
            for lad_name in ("BB_ENTRY_LADDER", "BB_EXIT_LADDER"):
                prev = 0.0
                for frac, _m in self._v[lad_name]:
                    n = (frac - prev) * cap
                    prev = frac
                    if n < 1 - 1e-9 or abs(n - round(n)) > 1e-9:
                        raise SettingsError(
                            f"{lad_name} x {cap_name} {cap:g}: a slice of {n:g} contracts — "
                            f"every slice must be a whole number of contracts (>= 1)")
        for n in ("MAX_DAILY_LOSS_USD", "MAX_DAILY_VOLUME_USD"):
            v = self._v.get(n)
            if v is None:
                if self._v.get("LIVE_TRADING"):
                    raise SettingsError(f"{n} is required for a LIVE start (the daily loss "
                                        f"limit and the daily volume cap) — or LIVE_TRADING "
                                        f"= False")
            elif isinstance(v, bool) or not isinstance(v, (int, float)) or not v > 0:
                raise SettingsError(f"{n} must be a number > 0 (USD) or None — got {v!r}")
        if self.OPT_CLOSE_DAYS > self.OPT_NO_ENTRY_DAYS:
            raise SettingsError("OPT_CLOSE_DAYS must not exceed OPT_NO_ENTRY_DAYS")
        if not isinstance(self.OPTION_CLIENT_OPTIONS, dict):
            raise SettingsError("OPTION_CLIENT_OPTIONS must be a dict (gateway_port, network, "
                                "account)")


def load(strategy_dir: Path) -> Settings:
    """The settings of the strategy in ``strategy_dir``
    (``<project>/strategies/<folder>``)."""
    d = Path(strategy_dir).resolve()
    proj = d.parents[1] / "project_settings.py"
    strat = d / "strategy_settings.py"
    if not proj.is_file():
        raise SettingsError(f"{d} is not inside a project: no {proj}")
    if not strat.is_file():
        raise SettingsError(f"no {strat}")
    return Settings(_module_dict(proj), _module_dict(strat), strategy_dir=d)
