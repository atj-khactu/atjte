"""The SINGLE-EXCHANGE engine (``ENGINE = 'single'``, 2026-12-09): one venue,
no hedge leg. :mod:`.single_engine` is the bot (import it only through
:func:`atjte.runtime.run_strategy`: it binds the strategy's settings at
import), :mod:`.logic` its pure decisions."""
