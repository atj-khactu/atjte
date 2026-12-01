"""GAMMA engine defaults — the first settings layer (the project's
``project_settings.py`` and the strategy's ``strategy_settings.py`` override
any name here, the later winning). Literals only.

The engine (``atjte.engines.gamma``): long COMEX gold options (OG) on the
Bollinger fair-basis signal of the GC future, delta-hedged with an MT5
symbol (XAUUSD). A buy-the-basis signal buys the ATM CALL, a sell-the-basis
signal buys the ATM PUT; the hedge trades the options' delta back to zero
whenever the net leaves ``DELTA_BAND_OZ``; an exit signal sells the options.
"""

# ── mode ─────────────────────────────────────────────────────────────────────
LIVE_TRADING = False            # False = DRY RUN: signals and would-be orders logged, nothing sent
CLOSE_ONLY = False              # True = no new options; exits and the hedge keep running

# ── the gateways (every connection is a gateway lease) ──────────────────────
#: the IBKR gateway trading the options; the future is read on it too (a
#: READ-ONLY lease: the futures bot on the same symbol keeps trading it)
OPTION_CLIENT_OPTIONS = {'gateway_port': 5661, 'network': 'paper', 'account': 'main'}
#: the MT5 gateway the hedge trades on
MT5_CLIENT_OPTIONS = {'gateway_port': 5621}
#: the MT5 gateway the SIGNAL's XAUUSD is read from (read-only); None = the
#: hedge's own
SIGNAL_MT5_CLIENT_OPTIONS = None

# ── the signal: the futures bot's Bollinger fair-basis ladder ────────────────
HEDGE_RATIO = 1.0               # spread = future mid − HEDGE_RATIO × MT5 mid; hedge oz = delta oz × it
BB_PERIOD_MIN = 240             # band window (minutes of 1 s samples)
BB_MIN_STD = None               # floor under sigma (spread points; None = off)
BB_ENTRY_LADDER = [(1.0, 1.0)]  # [(fraction of the cap, sigma mult), ...] rising to 1.0
BB_EXIT_LADDER = [(1.0, 0.0)]
BB_SHORT = True                 # trade the sell-the-basis side (puts)
BB_ZERO_RULE = False
CARRY_ANNUAL_PCT = None         # REQUIRED: the fair basis = offset + ref × pct/100 × days / 365
CONVERGENCE_DATE = None         # 'YYYY-MM-DD' the basis reaches spot (None = the future's first delivery day)
CARRY_OFFSET = 0.0
BB_CARRY_GATE = True            # long entries only below the fair basis, shorts only above
BB_CARRY_GATE_TOLERANCE = 0.0
BB_EXIT_HOLD_DISTANCE = None    # no exit while the spread is further than this from the fair basis
#: a level acts once BOTH the live spread and its average over this many
#: seconds are through it (the futures bot's BASIS_WINDOW_S)
SIGNAL_WINDOW_S = 30.0
#: a strategy folder whose spread_1s.json seeds the band window at start
#: (the futures bot's — then the bands are its bands from the first second);
#: None = this strategy's own file only (a 4 h warm-up otherwise)
SIGNAL_SEED_DIR = None

# ── sizing ───────────────────────────────────────────────────────────────────
MAX_LONG_CONTRACTS = 1          # calls held at most (the long-basis cap)
MAX_SHORT_CONTRACTS = 1         # puts held at most (the short-basis cap)
CLIP_CONTRACTS = 1              # one option order's size
MAX_PREMIUM_USD = None          # premium paid for what is held, at most (None = no cap)

# ── the options ──────────────────────────────────────────────────────────────
#: which expiry: the option market symbols start with this (the expiry's
#: last trade date, YYMMDD) — e.g. 'GC/USD:USD-270126' for OGG7
OPTION_PREFIX = ''
#: the hour (UTC) the options stop trading on their last day (OG: 13:30 New York)
OPTION_EXPIRY_HOUR_UTC = 18.5
RISK_FREE_RATE = 0.04
OPT_MAX_SPREAD = 3.0            # an ENTRY only while the option's bid-ask is at most this (USD/oz)
OPT_REPRICE_S = 3.0             # a working order steps toward the far touch this often
OPT_MAX_WAIT_S = 30.0           # ... and sits AT the far touch (it crosses) from then on
OPT_QUOTE_WAIT_S = 15.0         # an option's first quote is waited for this long, then the entry is skipped
OPT_NO_ENTRY_DAYS = 7.0         # no entries this close to the options' expiry (days)
OPT_CLOSE_DAYS = 2.0            # every option is sold this close to expiry, signal or not
IV_FALLBACK = None              # sigma used for a leg whose mid gives none (None = no hedge until it does)

# ── the hedge ────────────────────────────────────────────────────────────────
DELTA_BAND_OZ = 10.0            # re-hedge once the net delta is more than this from zero (oz)
HEDGE_MIN_INTERVAL_S = 1.0
MAX_HEDGE_LOTS = 5.0            # one re-hedge larger than this is refused (a sizing error)
MAX_HEDGE_FAILURES = 3          # this many failed re-hedges in a row HALT the bot
HEDGE_COMMENT = 'gamma'

# ── daily limits (REQUIRED live: the engine refuses a LIVE start without both) ─
#: below this loss on the day (UTC; options + hedge, realized + unrealized,
#: fees included) the bot is CLOSE-ONLY until the next UTC day: no entries,
#: exits and re-hedging go on
MAX_DAILY_LOSS_USD = None
#: once this much notional traded today (options at the future's price x
#: contract size + hedge lots x contract size x price), no new entries
MAX_DAILY_VOLUME_USD = None

# ── health ───────────────────────────────────────────────────────────────────
FEED_STALE_S = 15.0             # a price older than this: no signal, no new orders, no re-hedge
LOOP_S = 0.25
RECONCILE_S = 60.0              # the option book is checked against the gateway's positions this often
VOL_LOG_MIN = 15.0              # realized vs implied volatility logged this often
RV_WINDOW_H = 24.0              # realized volatility over this many hours of minute closes
