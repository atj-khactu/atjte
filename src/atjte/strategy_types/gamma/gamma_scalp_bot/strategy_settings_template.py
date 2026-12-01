"""Gamma scalping strategy settings (``atjte.strategy_types.gamma.gamma_scalp_bot``).

Long OG options on the GC future's Bollinger fair-basis signal — the same
ladder and fair basis as the GCG7 futures bot — delta-hedged on XAUUSD. Any
engine default (``atjte.engines.gamma.base_settings``) may be redefined
here for this strategy alone. Literals only.
"""
STRATEGY_TYPE = 'gamma_scalp_bot'
LIVE_TRADING = False            # False = DRY RUN: nothing is sent
CLOSE_ONLY = False

# ── the gateways ─────────────────────────────────────────────────────────────
OPTION_CLIENT_OPTIONS = {'gateway_port': 5661, 'network': 'paper', 'account': 'main'}
MT5_CLIENT_OPTIONS = {'gateway_port': 5621}          # the hedge (IC Markets demo)
SIGNAL_MT5_CLIENT_OPTIONS = {'gateway_port': 5620}   # the signal's XAUUSD, read-only (the futures bot's)

# ── the signal (the GCG7 futures bot's) ──────────────────────────────────────
BB_PERIOD_MIN = 240
BB_MIN_STD = 0.25
BB_ENTRY_LADDER = [(0.5, 1.0), (1.0, 1.5)]
BB_EXIT_LADDER = [(0.5, 1.0), (1.0, 0.5)]
BB_SHORT = True
CARRY_ANNUAL_PCT = 4.2
CONVERGENCE_DATE = '2027-02-01'
BB_CARRY_GATE = True
BB_CARRY_GATE_TOLERANCE = 0
BB_EXIT_HOLD_DISTANCE = 20.0
SIGNAL_WINDOW_S = 30.0
SIGNAL_SEED_DIR = None          # e.g. the GCG7 strategy folder: its spread_1s.json seeds the bands

# ── sizing ───────────────────────────────────────────────────────────────────
MAX_LONG_CONTRACTS = 2
MAX_SHORT_CONTRACTS = 2
CLIP_CONTRACTS = 1
MAX_PREMIUM_USD = 50000

# ── options and the hedge ────────────────────────────────────────────────────
OPT_MAX_SPREAD = 3.0
OPT_REPRICE_S = 3.0
OPT_MAX_WAIT_S = 30.0
OPT_NO_ENTRY_DAYS = 7.0
OPT_CLOSE_DAYS = 2.0
DELTA_BAND_OZ = 10.0
MAX_HEDGE_LOTS = 3.0

# ── daily limits (REQUIRED live) ─────────────────────────────────────────────
MAX_DAILY_LOSS_USD = 5000        # close-only for the rest of the UTC day below -5,000 USD (options + hedge)
MAX_DAILY_VOLUME_USD = 5000000   # no new entries once 5M USD of notional traded today
