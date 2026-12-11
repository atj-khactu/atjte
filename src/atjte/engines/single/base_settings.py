"""ENGINE DEFAULTS of the single-exchange engine (``ENGINE = 'single'``).

Three layers, the later winning: these defaults, the project's
``project_settings.py`` (the identity: EXCHANGE_ID, SYMBOL_VENUE — no
default here), the strategy's ``strategy_settings.py``. Literals only: the
control panel reads this file with an AST reader.
"""

# --- Mode ---
LIVE_TRADING = False          # False = DRY RUN: every intended order is shown, none sent
CLOSE_ONLY = False            # True = only orders that reduce the position

# --- The venue leg (written by the panel from the gateway picked) ---
MARKET_KIND = 'auto'          # 'spot' | 'swap' | 'auto': a guard, the bot refuses another kind
UNIT_LABEL = 'units'          # what one base unit is called (display only)
ACCOUNT = ''                  # the gateway account ('' = its main)
VENUE_CLIENT = ''             # the gateway connector ('' = the venue's default)
VENUE_CLIENT_OPTIONS = {}     # its options (gateway_port, account, network)
BASE_INVENTORY_UNITS = 0.0    # spot: base coin held that is not this bot's position

# --- Risk (a LIVE start needs both position caps and the daily loss limit) ---
MAX_POSITION_UNITS = None     # longest position (base units); every resting buy counts as filled
MAX_SHORT_UNITS = None        # shortest (base units, positive); None = MAX_POSITION_UNITS
MAX_DAILY_LOSS_USD = None     # mark-to-market loss of the risk day that stops entries (quote ccy)
MAX_DAILY_VOLUME_USD = None   # traded notional of the risk day that stops entries (quote ccy)

# --- Quoting mechanics ---
QUOTE_INTERVAL_S = 1.0        # the loop's pace; a ticker push wakes it sooner
REQUOTE_MIN_MOVE = 0.0        # price points an order's wanted price must move before it is amended
ORDER_OPS_PER_S = 2.0         # order operations per second (place + amend + cancel)
VENUE_TICKER_STALE_S = 30.0   # a ticker unchanged this long is not priced against
POSITION_READ_S = 30.0        # how often the venue's position is read back (the venue is the truth)

# --- Reporting / supervision ---
REPORT_SNAPSHOT_S = 5.0       # report/snapshot.json cadence
STATE_WRITE_S = 1.0           # bot_state.json (the heartbeat) cadence
PANEL_LEASE_S = 60.0          # a bot the panel started exits once the panel is silent this long
