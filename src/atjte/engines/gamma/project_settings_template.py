"""PROJECT settings of a GAMMA project (``atjte.engines.gamma``): the future
the signal reads, the options' expiry, the MT5 symbol the delta is hedged
on and the magic of that hedge. Every strategy under ``strategies/`` shares
them. Literals only: the control panel reads this file with an AST reader.

The engine defaults are ``atjte.engines.gamma.base_settings``; any of them
may be redefined here (for every strategy of the project) or in a
strategy's ``strategy_settings.py`` (for it alone).
"""
ENGINE = 'gamma'
EXCHANGE_ID = 'ibkr'
SIGNAL_SYMBOL = 'GC/USD:USD-270224'      # the future: the signal's leg and the options' underlying
OPTION_PREFIX = 'GC/USD:USD-270126'      # the options traded: OGG7 (last trade 2027-01-26)
SYMBOL_MT5 = 'XAUUSD'
MT5_MAGIC = 0                             # REQUIRED: the hedge book's magic (one per project)
UNIT_LABEL = 'oz'
