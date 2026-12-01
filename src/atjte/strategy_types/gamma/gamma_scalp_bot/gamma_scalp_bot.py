"""Gamma scalping: long OG options on the futures bot's Bollinger fair-basis
signal (ATM calls to buy the basis, ATM puts to sell it), delta-hedged on
MT5 inside a band. The whole strategy is the engine
(:mod:`atjte.engines.gamma.gamma_bot`); this type only runs it.

    python -m atjte bot <project>/strategies/gamma_scalp_bot
"""
from __future__ import annotations

import sys
from pathlib import Path

from atjte.engines.gamma import gamma_bot as _engine   # noqa: F401  (check_report reads it)

ENGINE = _engine


def main() -> int:
    return _engine.main(Path(sys.path[0]))


if __name__ == "__main__":
    raise SystemExit(main())
