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
INVENTORY_TARGET = 'fixed'    # spot: the position's zero: 'fixed' = BASE_INVENTORY_UNITS,
                              # 'balanced' = half the pair's value in each coin (base + quote / mid) / 2,
                              # taken at start and at each risk-day roll, held in between
INVENTORY_TARGET_STEP = 0.0   # 'balanced': the target rounded to a multiple of this (base units; 0 = not)

# --- Risk (a LIVE start needs both position caps and the daily loss limit) ---
MAX_POSITION_UNITS = None     # longest position (base units); every resting buy counts as filled
MAX_SHORT_UNITS = None        # shortest (base units, positive); None = MAX_POSITION_UNITS
REQUIRE_POSITION_CAP = True   # False: the strategy's position_caps() sets the caps (a LIVE
                              # start then does without MAX_POSITION_UNITS; a cap it leaves
                              # unset pulls that market's orders while LIVE)
MAX_DAILY_LOSS_USD = None     # mark-to-market loss of the risk day that stops entries (quote ccy)
REQUIRE_DAILY_LOSS_LIMIT = True   # a LIVE start needs MAX_DAILY_LOSS_USD or MAX_DAILY_DRAWDOWN_USD
                                  # False: it does without either (a
                                  # strategy type that sets it says why, e.g. a hedged book)
MAX_DAILY_VOLUME_USD = None   # traded notional of the risk day that stops entries (quote ccy)
DAILY_VOLUME_ACTION = 'close_only'  # past it: 'close_only' (until the next risk day) or
                              # 'stop' (every order pulled, no trading until the bot restarts)
RISK_TZ = ''                  # the risk day's timezone (IANA, e.g. 'Europe/Prague': the day rolls at
                              # its midnight); '' = the workspace's
MAX_DAILY_DRAWDOWN_USD = None # the risk day's PnL this far below the day's HIGH (the start
                              # counts as 0) stops trading: every order pulled, none sent until a
                              # restart (and none again that day). Quote ccy, or '1%' of the
                              # day's capital (the account's value at the day's start)
HALT_ON_FEE = False           # True: a fill that pays a commission (fee > 0; a rebate does not)
                              # stops trading: every order pulled, none sent until the bot restarts

# --- Quoting mechanics ---
POLL_INTERVAL_S = 1.0         # longest wait for a websocket event; a pass it starts only polls
                              # and cancels (orders are placed and amended on events)
REQUOTE_MIN_MOVE = 0.0        # price points an order's wanted price must move before it is amended
REQUOTE_MIN_MOVE_BPS = 0.0    # the same in bps of the order's price; both set: the larger applies
LOSS_CONFIRM_S = 5.0          # a daily-loss breach must hold this long, on the venue's position, to halt
MAX_ORDER_ERRORS_IN_A_ROW = 10   # failed order operations in a row that stop the bot (0 = never)
AMEND_NONBLOCKING = False        # send an amend and go on (one per order in flight), its reply applied when it comes
RATE_LIMIT_PAUSE_S = 15.0       # the venue says rate limit: every order pulled, no quoting for this long
RATE_COUNTER_MAX = 0            # the venue's order-rate counter limit for this pair (Kraken: Starter 60, Intermediate 125, Pro 180; 0 = not tracked)
RATE_COUNTER_DECAY_PER_S = 2.34 # how fast it drains (Kraken: Starter 1, Intermediate 2.34, Pro 3.75 per second)
RATE_COUNTER_RESERVE = 10.0     # points kept free: amends and new orders wait above max - reserve (cancels always go)
ORDER_OPS_PER_S = 2.0         # order operations per second (place + amend + cancel)
VENUE_TICKER_STALE_S = 30.0   # a ticker unchanged this long is not priced against
POSITION_READ_S = 15.0        # how often the venue's position is read back (the venue is the truth)

# --- Reporting / supervision ---
REPORT_SNAPSHOT_S = 5.0       # report/snapshot.json cadence
STATE_WRITE_S = 1.0           # bot_state.json (the heartbeat) cadence
PANEL_LEASE_S = 60.0          # a bot the panel started exits once the panel is silent this long
