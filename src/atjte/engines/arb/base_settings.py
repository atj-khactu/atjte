"""Engine defaults shared by every strategy under ``strategies/`` — the venue
plumbing of ``atjte.engines.arb.arb_bot``: which markets, quote mechanics, MT5
hedging, reconcile, session gate, margin / funding gates, error handling.

A strategy's own ``strategies/<name>/strategy_settings.py`` holds ONLY what
that strategy needs — ``LIVE_TRADING`` and its tunables (band parameters,
grid geometry, position caps). Any name defined here can be overridden there
by simply redefining it (e.g. ``MT5_TERMINAL_PATH = r"C:\\...\\terminal64.exe"``
to pin one strategy to a terminal, or ``CLOSE_ONLY = True`` to wind one
down); the engine logs the names it finds overridden at startup. Everything
NOT redefined comes from here, so the settings that must agree across the
strategies (``EXCHANGE_ID``, ``SYMBOL_*``, ``MT5_MAGIC`` — one market, one
MT5 hedge book) agree by construction: they are in the project's
``project_settings.py``, the layer between this file and the strategy file.

Literals only: dashboards read this file with an AST literal reader, never
by importing it.

**Units.** Every size in this project is in BASE UNITS of the crypto market —
oz for a gold token, BTC for bitcoin, ETH for ether. On a contract market
the engine converts contracts to base units itself (``contractSize``), so
nothing outside ``atjte.engines.arb.venue`` ever sees a contract. One MT5 lot is
``contract_size`` base units, read from the broker at startup.
``UNIT_LABEL`` below is what logs and the dashboard call one unit.

**Spot or perpetual.** The same engine trades both; see
``atjte.engines.arb.venue`` for the table of what differs. The settings that only
apply to one kind say so, and are simply ignored on the other.
"""

# ── The two legs ─────────────────────────────────────────────────────────────
# The identity — EXCHANGE_ID (the CCXT id), SYMBOL_VENUE (the CCXT unified
# symbol on it), SYMBOL_MT5 and MT5_MAGIC — has NO engine default: it lives
# in the project's project_settings.py (see project_settings_template.py).
# What follows are the engine defaults a project may override there.

# Guard, not a switch: 'spot' or 'swap' asserts what SYMBOL_VENUE is expected
# to be and the bot refuses to start if the venue disagrees (a symbol typo
# that silently lands on the wrong market kind is the failure this catches).
# 'auto' takes whatever the market says.
MARKET_KIND = 'auto'
# CCXT 'defaultType' for venues that serve several market kinds from one id
# (binance: 'spot' | 'future' | 'delivery'; hyperliquid: 'swap' | 'spot').
# Empty = the venue's own default. Kraken and Kraken Futures are separate
# CCXT ids and need nothing here.
DEFAULT_TYPE = ''
# What one base unit is called in logs and on the dashboard ('oz', 'BTC',
# 'ETH', 'units'). Display only — it never changes a calculation.
UNIT_LABEL = 'units'
# What the strategy's SIZE settings count — the level size, order volume,
# order / exit clips and position caps (GRID_LEVEL_UNITS, ORDER_VOLUME,
# ORDER_SIZE_UNITS, EXIT_CLIP_UNITS, MAX_POSITION_UNITS, MAX_SHORT_UNITS):
# 'units' = base units (oz); 'contracts' = the venue's contracts (one MGC
# contract = 10 oz), multiplied by the market's contract size once the venue
# has connected. Everything else stays in base units: the hedge threshold and
# reconcile tolerances (measured against MT5 lots) and the spot inventories.
# The control panel writes 'contracts' into every project it creates.
SIZE_UNIT = 'units'

# --- Leg ratio: spread = venue price − HEDGE_RATIO × MT5 price ---------------
# For two instruments on the SAME underlying quoted in different sizes — a
# GLD share vs XAUUSD (one share ≈ 0.092 oz), a 1/10 oz token vs the ounce,
# XAUT vs a GLD CFD (one oz ≈ 10.9 shares). HEDGE_RATIO is k, the MT5 units
# ONE venue unit is worth, and it does two jobs at once:
#   - the SIGNAL: spread = venue − k × MT5 (USD per venue unit), so every
#     strategy's levels, bands, grid steps and spread windows are in USD per
#     VENUE unit; a buy is priced at k × MT5 bid + level, a sell at
#     k × MT5 ask + level;
#   - the HEDGE: a venue position of P units is hedged by −k × P MT5 units, so
#     one MT5 lot covers contract_size / k venue units. Every size setting
#     (HEDGE_THRESHOLD_UNITS, the reconcile tolerances, the strategies' caps)
#     stays in VENUE units; the engine converts.
# 1.0 (the default) is the plain one-to-one spread, as before. Must be > 0.
# Changing it on a project that holds a position re-sizes the hedge at the
# next parity check, and the 1 s spread samples of the old ratio are dropped.
HEDGE_RATIO = 1.0
# The guard on it: k must match the prices — venue mid ÷ MT5 mid (a GLDX
# share at 397.6 against XAUUSD at 4,340 implies 0.0916). A k further than
# this fraction from that is refused: the bot will not START with it (the
# check runs before the first hedge; prices it cannot read refuse too), and
# a running bot takes its quotes down while the live prices disagree (a
# dislocation — hedging carries on at the verified k). ±10% leaves room for
# an ETF's premium, a perp's basis, a token's premium; the mistakes it is for
# (10×, 1/10×, an inverted k, grams for ounces) are 90% to 3000% off.
# None turns the check off.
HEDGE_RATIO_TOLERANCE = 0.10
# The operator's written acknowledgement of a k the prices DISAGREE with: the
# bot starts (with a loud warning, and the panel's red RATIO OVERRIDE chip)
# only when this equals HEDGE_RATIO exactly — so it covers that one k and
# lapses the moment k changes. Written by the panel's "start anyway" box,
# never needed for a k that matches. PROJECT file only, like HEDGE_RATIO.
HEDGE_RATIO_OVERRIDE = None
# The ratio FITTED from the prices instead of typed (a future vs an ETF: MGC
# vs GLD, whose shares-per-ounce drifts with the fund's fees and its premium).
# With HEDGE_RATIO_FIT_SYMBOL set — a symbol on the HEDGE gateway priced like
# the venue (per venue unit: 'XAUUSD' for an ounce future) — k is the linear
# regression of that symbol's closes on SYMBOL_MT5's, THROUGH THE ORIGIN
# (k = Σxy / Σx²: no intercept, so a new fit moves the spread by Δk × the
# hedge price — cents a day — never by the slope/intercept trade-off an
# intercept brings on a narrow price range). Both from the hedge gateway's
# bars (HEDGE_RATIO_FIT_TIMEFRAME, the last HEDGE_RATIO_FIT_DAYS days, joined
# by bar time). Fitted at start (a fit of the same UTC day is reused from
# ratio_fit.json) and again each day at HEDGE_RATIO_FIT_UTC; a new k re-sizes
# the hedge at the next parity check, like an FX re-size. No fit at start =
# the bot refuses to start; a failed daily fit keeps the last k. A fit
# further than HEDGE_RATIO_FIT_MAX_CHANGE from the running k is NOT taken (a
# bad bar, a split): the bot logs it and keeps its k. HEDGE_RATIO stays the
# operator's expected k, and the HEDGE_RATIO_TOLERANCE guard checks the
# fitted one. PROJECT file only, like HEDGE_RATIO. None = off (k = HEDGE_RATIO).
HEDGE_RATIO_FIT_SYMBOL = None
HEDGE_RATIO_FIT_DAYS = 30
HEDGE_RATIO_FIT_TIMEFRAME = 'H1'
HEDGE_RATIO_FIT_UTC = '21:15'        # HH:MM UTC, after the US cash close
HEDGE_RATIO_FIT_MAX_CHANGE = 0.02    # a fraction of k
HEDGE_RATIO_FIT_MIN_BARS = 50        # fewer joined bars = no fit
# --- Quote currency: legs priced in DIFFERENT currencies ---------------------
# Hyperliquid xyz:JP225 is priced in USD (1 point = $1 a contract), the
# broker's JP225 in JPY (1 point = JPY 1 a unit): the same NUMBER, so the
# spread and HEDGE_RATIO (k ~ 1) are unaffected, but a point is worth ~158x
# more on the venue. The MT5 FX pair converting the venue's currency into the
# CFD's profit currency ('USDJPY') sizes the hedge by VALUE: k x fx MT5 units
# per venue unit. fx is the OPEN of the current H1 bar, so it changes once an
# hour and FX noise cannot churn small hedges; at each new hour the parity
# check re-sizes the hedge once. The bot REFUSES TO START when the legs'
# currencies differ and this is None, or match and this is set. PROJECT file.
FX_CONVERSION_SYMBOL = None

# --- Spot only: coin the account holds that is NOT this bot's position ------
# Spot cannot go short. A spot bot can nevertheless quote a sell side by
# selling base it already holds and hedges elsewhere (a perp short, say):
# the bot's position is ``base balance − BASE_INVENTORY_UNITS`` and only that
# is hedged on MT5, so the number MUST track the real holding. 0 on a
# perpetual market, where the position is the venue's own signed position and
# short is outright.
BASE_INVENTORY_UNITS = 0.0
# SPOT ONLY — base coin on the same account that belongs to NO book here (a
# manual holding the bot must ignore entirely): excluded from the position
# the bot quotes around and reconciles, on top of BASE_INVENTORY_UNITS.
POSITION_BASE_UNITS = 0.0
# SPOT ONLY, with DYNAMIC_ALLOCATION on — "Base inventory %" (2026-12-01):
# the base inventory is not BASE_INVENTORY_UNITS but this % of the account's
# value in base units, V = base held + quote held / mid (50 = flat is an even
# split between the two currencies). Taken at EVERY START from the account
# as it is (before the startup hedge check: a deposit or withdrawal made
# with the bot stopped is hedged there, once) and at each risk-day roll,
# then HELD in between (a running bot never re-sizes on a balance change).
# Recorded in inventory_state.json. The caps replace the
# fixed MAX_* ones: short = the inventory x ALLOCATION_PCT / 100 (a short
# sells the base held), long = (V - the inventory) x ALLOCATION_PCT / 100
# (a long spends the quote). With dynamic allocation off: the typed
# BASE_INVENTORY_UNITS and the fixed caps; None = the typed value always.
BASE_INVENTORY_PCT = 50.0

# What the panel's headline "Today's PnL" is for a SPOT strategy (2026-12-02;
# display only - the bot's own day book, MAX_DAILY_LOSS_USD and the
# drawdown are unchanged):
#   "realized" - the average-cost replay of today's fills (the default)
#   "nav"      - the change in both accounts' NAV since the day's start
#                (the 1-min Equity snapshots), less deposits and plus
#                withdrawals: everything the account made, the held
#                inventory's move included
PNL_BASIS = "realized"

# --- The gateways: how this bot reaches every platform ----------------------
# A bot holds NO venue key and NO terminal login, and opens no venue or
# terminal connection of its own. Every platform connection goes through a
# GATEWAY (atjte.gateways) — a per-account / per-terminal daemon that owns the
# keys, the sockets, the order transport and the per-bot dead man's switch,
# and leases them to the bots over loopback. Start the gateways from the
# control panel's Gateways page (or atjte-gateway NAME).
#
# The crypto leg's connector (atjte.clients.gateway), by dotted path.
# '' = the venue's default gateway (atjte.venues.gateway_connector):
#   Hyperliquid -> HyperliquidGatewayClient     (the machine's Hyperliquid gateway)
#   Lighter     -> LighterGatewayClient         (the machine's Lighter gateway)
#   any other   -> CcxtGatewayClient            (the exchange's CCXT gateway)
# Kraken spot / Kraken Futures may take the Kraken FIX gateway instead:
#   VENUE_CLIENT = 'atjte.clients.gateway.KrakenFixClient'
#   VENUE_CLIENT = 'atjte.clients.gateway.KrakenFuturesFixClient'
# VENUE_CLIENT_OPTIONS is passed to its constructor: the gateway's port and
# the gateway ACCOUNT to trade, e.g. {'gateway_port': 5650, 'account': 'main'}
# (the engine adds client_name — the strategy key — and symbol itself). The
# gateway says whether it amends in place; where it cannot (Coinbase, Kraken
# derivatives FIX) the engine re-prices by cancel + place on the same lease.
VENUE_CLIENT = ''
VENUE_CLIENT_OPTIONS = {}
# The MT5 hedge's connector: the terminal's MT5 gateway, which holds the
# terminal (its path and login check) for every bot and pushes the ticks.
# Built with magic=MT5_MAGIC, client_name and log, plus MT5_CLIENT_OPTIONS
# ({'gateway_port': 5620}). '' = atjte.clients.gateway.MT5GatewayClient.
# A cTrader account instead: 'atjte.clients.gateway.CTraderGatewayClient'
# ({'gateway_port': 5625}) — its cTrader gateway answers on the same wire.
# PROJECT file: one hedge book.
MT5_CLIENT = ''
MT5_CLIENT_OPTIONS = {}
# 'fix' = take the Kraken FIX gateway's connector when VENUE_CLIENT is ''
# (a Kraken venue only). Any other value is informative: HOW the gateway
# sends orders (websocket where the venue can, else REST) is set in the
# gateway's own gateway.json, for every bot on it.
ORDER_TRANSPORT = ''

# --- Quote mechanics ---
# The fast pass re-reads the MT5 tick (local IPC, costs nothing venue-side)
# and re-prices every resting quote that drifted >= REQUOTE_MIN_MOVE —
# price-only changes are AMENDED in place where the venue supports editOrder
# (1 API call, keeps the order id and the post-only flag); size changes, and
# venues without amend, fall back to cancel/replace. It also bounds
# fill->hedge latency. Actual venue calls are paced by a token bucket
# (burst + sustained rate).
TICK_INTERVAL_S = 2.0        # slow housekeeping (polls, reconcile, margin, state)
# The main loop is EVENT-driven: it wakes on a websocket fill (hedged at
# once), on a venue BBO push and on an MT5 tick (the terminal has no push
# API — the tick is polled every MT5_TICK_POLL_S over local IPC) and runs
# the fast pass — re-price, amend — right then. Bursts are coalesced: two
# passes are never closer than QUOTE_THROTTLE_S (the deferred pass applies
# the LATEST state when the throttle lapses), and a pass runs at least
# every QUOTE_REFRESH_INTERVAL_S in a quiet market (keeps the basis window
# and the 1 s samples fed, the session gate current).
# How often the bot's 1 s spread samples are written to spread_1s.json --
# the control panel's spread chart is exactly as live as this file (it
# re-reads it on change, every couple of seconds). 1 s = live; the write is
# compact JSON, ~170 KB for three hours of samples.
SAMPLES_PERSIST_S = 1.0
# Spread SAMPLE filter: what the RECORDED spread keeps out — the 1 s samples
# (spread_1s.json: the chart, the Bollinger bands), a Bollinger strategy's
# 1-min closes and the report's 1 m bars. It never touches the live spread
# the quotes are priced off. Each is off at None / 0.
# - LEG_FRESH_S: a sample only while BOTH legs ticked within this many
#   seconds. At a close one leg freezes while the other still moves (the CME
#   17:00 ET close: GC printed a closing mid against a frozen XAUUSD — a
#   +14 spike, 2026-11-19), and a frozen leg is carried into the bars.
#   Off, a closed market's bars carry the last prices forward.
# - REOPEN_S: no sample for this long after the MT5 quote starts moving
#   again (the first prints of a reopen: one leg updates before the other).
# - SPIKE_MAX (spread points): a sample further than this from the median of
#   the last SPREAD_SPIKE_WINDOW kept samples is dropped — unless the move
#   lasts SPREAD_SPIKE_CONFIRM_S, which makes it a new level, kept from then.
SPREAD_SAMPLE_LEG_FRESH_S = None
SPREAD_SAMPLE_REOPEN_S = None
SPREAD_SPIKE_MAX = None
SPREAD_SPIKE_WINDOW = 60          # kept 1 s samples the median is taken over
SPREAD_SPIKE_CONFIRM_S = 30.0
QUOTE_REFRESH_INTERVAL_S = 0.1  # fallback pass cadence in a quiet market (s)
QUOTE_THROTTLE_S = 0.05         # min spacing between event-driven passes (s)
MT5_TICK_POLL_S = 0.01          # MT5 tick poll between events (s, local IPC)
# USD the target price must move before a resting quote is re-priced.
# 0 = follow EVERY change of the reference: the quote moves whenever its
# target differs from the resting price by at least one price tick (targets
# are tick-rounded, so an unchanged price is never re-sent). Costs one op
# per move where the venue amends (Kraken spot ws/FIX) and TWO where it does
# not (Kraken Futures: cancel + place, the quote briefly off the book) --
# size ORDER_OPS_PER_S below, and a gateway's ops_per_s, for the tick rate.
REQUOTE_MIN_MOVE = 0.25
# Amends sent WITHOUT waiting for the venue's reply (2026-11-30, OKX: each
# amend took ~345 ms there and back, and nothing else went out meanwhile, so
# a quote ran up to two round trips behind the reference and was picked off).
# The reply is applied when it arrives: the order's confirmed price moves only
# on the venue's OK, a refusal leaves it where it was, "gone" settles it, and
# a reply for an order already settled is dropped. At most AMEND_MAX_INFLIGHT
# amends per order wait for a reply at once; the next re-price waits for one to
# come back. A venue whose amend REPLACES the order (Hyperliquid: a new id) is
# held to ONE in flight per order: the replacement rests only the unfilled
# part, a fill under the new id is held until the reply names it, and a
# replacement of an order settled meanwhile is cancelled at once.
AMEND_NONBLOCKING = False
AMEND_MAX_INFLIGHT = 2
ORDER_OPS_BURST = 10.0       # token bucket: max burst of order API calls
# sustained order-call rate (amend=1, cancel/replace=2). None = by venue:
# 20/s on IBKR and on a Kraken FIX gateway, 10/s elsewhere; a number wins.
ORDER_OPS_PER_S = None
ORDERS_SAFETY_POLL_S = 30.0  # REST open-orders backstop for missed ws fills
SETTLE_GRACE_S = 2.0         # wait this long for the ws fill before REST-settling
                             # an order that left the book (avoids double booking)
VENUE_TICKER_STALE_S = 60.0  # ws BBO older than this -> the bot SLEEPS (quotes down,
                             # reconcile only) until the feed is fresh again. A
                             # pricing judgement (the ticker feed is change-
                             # triggered), NOT a liveness check — that is the
                             # connection clock in venue_feed.

# --- Order flags ---
# Exits (orders that reduce the position) are sent reduce-only WHERE THE
# VENUE HAS THE FLAG (contract markets): the venue itself then guarantees an
# exit can never flip the position, whatever the bot's bookkeeping believes.
# On spot there is no such flag and the size clamp is the guard; the engine
# drops the parameter rather than have the venue reject the order.
REDUCE_ONLY_EXITS = True
# MAKER or TAKER. Off (the default), every order is a post-only MAKER limit,
# clamped inside the book: it can only ever rest, never take. On, that
# purpose's orders are plain limits AT THEIR LEVEL's price (k × MT5 bid +
# level for a buy, k × MT5 ask + level for a sell), not clamped: when the
# book is already through the level the order TAKES what is there at that
# price or better — never past it, which on a thin book is the protection —
# and otherwise it rests like any limit. A taker fill pays the venue's taker
# fee (Kraken Futures base tier 0.05% vs 0.02% maker), which the level does
# not include: set levels wide enough to cover it. Such an order is re-priced
# by cancel/replace, never amended (an amend could re-flag it post-only on
# some transports). The margin de-risk exit is always a maker order.
ALLOW_TAKER_ENTRY = False    # entries may take liquidity
ALLOW_TAKER_EXIT = False     # exits (take-profits, closes) may take liquidity
# --- The control panel's lease (bots the panel STARTED only) ---------------
# A bot the panel (ACP) launched is handed its heartbeat file
# (ATJ_PANEL_HEARTBEAT); when that heartbeat is older than this, the bot
# exits exactly as the Stop button stops it: resting orders cancelled, the
# normal teardown, the hedged position left as it is. A panel restart inside
# the lease keeps the bot. A bot started on its own (a terminal) has no
# heartbeat to watch and ignores this. None = never exit on the panel.
PANEL_LEASE_S = 60.0

# --- MT5 hedging ---
# Every booked venue fill is immediately mirrored on MT5 (opposite market
# order on SYMBOL_MT5, magic-tagged). ONE attempt, no retry loop: on failure
# all crypto quotes come down (no new exposure) and the reconcile below is
# the safeguard that repairs parity. Keep the threshold >= one broker min lot
# in base units — residues below it cannot be hedged. None = exactly one MT5
# min lot (read from the terminal at start, in base units).
# MT5_MAGIC (the hedge book's tag, unique per PROJECT) is identity: it is
# in project_settings.py, allocated by the control panel.
# A hedge bigger than the symbol's volume_max is sent as several orders of
# at most volume_max lots; one needing more than 20 is refused unsent (a
# sizing error, not a fill). A refusal whose retcode says the request itself
# is wrong (10014 invalid volume, ...) is not resent unchanged: the same
# hedge is held for MT5_REFUSED_HOLD_S and the refusal is the bot's error.
MT5_REFUSED_HOLD_S = 600.0
# Startup refuses a LIVE start when SYMBOL_MT5 holds positions of ANOTHER
# magic on the side this bot's startup hedge would add to: that is how an
# inherited hedge book looks (a project whose MT5_MAGIC changed, tickets
# opened by hand) -- the bot cannot see it and would hedge on top of it.
# Close or re-tag those tickets, or list their magics here: their positions
# then COUNT as this bot's hedge book (parity, reconcile, the risk ledger).
# The bot never closes them (the gateway closes only its own magic's tickets;
# on a hedging account a reducing hedge opens a new opposite ticket), and a
# NETTING account still refuses another magic. e.g. [77001].
MT5_ADOPT_MAGICS = []
MT5_DEVIATION_POINTS = 20
HEDGE_THRESHOLD_UNITS = 1.0
# How a hedge's leftover under one MT5 lot step is rounded. 1.0 = DOWN: a
# leftover of up to a whole step (a whole min lot under the minimum) stays
# unhedged until more fills add to it. 0.75 = UP from three quarters: e.g.
# with a 1-lot step, a 0.8-lot gap is hedged with 1 lot (0.2 over), a 0.6 one
# is carried; a hedge reverses only once the gap has moved half a lot back,
# so no gap trades a lot back and forth. Must be above 0.5 and at most 1.0.
# Below 1.0, HEDGE_THRESHOLD_UNITS / RECONCILE_TOLERANCE_UNITS = None follow
# it (that share of a min lot); a value written above it holds the rounding.
HEDGE_ROUND_FRACTION = 1.0
# HOW the fill is hedged:
#   'event'  -- the websocket fill callback hands the fill straight to a
#               dedicated hedge thread, which sends the MT5 market order for
#               the FILL'S size at once: fill push -> order_send, no venue
#               read in between and nothing on the quote loop's thread.
#               Fills that arrive while an order is in flight coalesce into
#               the next one; a sub-lot delta is carried into the next. The
#               parity hedge below stays as the safety net: on a fill the
#               loop schedules the reconciler's re-check instead of hedging
#               again, so a drift that PERSISTS (partial MT5 fill, rejected
#               order, a fill the socket never delivered) is corrected by the
#               hedge that reads both legs -- and a stale read right after
#               the fast hedge can never double it.
#   'parity' -- the original: on every booked fill the loop re-reads the
#               venue position (REST) and the MT5 book, then drives MT5 to
#               -(venue position). Correct, but the REST round trip sits
#               between the fill and the MT5 order.
# Startup and the reconciler always hedge by parity, whichever mode.
HEDGE_MODE = 'event'
# Hedging on/off (2026-12-02). False = PURE MARKET MAKING on the Quote
# exchange: the Hedge (MT5) leg stays the PRICE SOURCE - the bands, levels
# and freshness gates read it as before, so its gateway must still run - but
# the bot sends it NO order: no fill is hedged, no startup or parity hedge,
# no reconciler, no unhedged alarm, no MT5 health / volume-limit gate on
# quoting. The position is OPEN market risk: the position caps (fixed or
# dynamic) and the daily loss limit are what bound it. A hedge already on
# MT5 is left as it is (the bot says so at start) - close it by hand.
# Refused with EXECUTION_MODE 'market' / 'ioc' (a market PAIR is two legs).
HEDGE_ENABLED = True

# --- Execution: resting limit quotes, or a MARKET PAIR ---
# 'limit' (the default) rests post-only quotes on the venue and hedges each
# fill on MT5. 'market' rests nothing: when an order's basis trigger arms,
# the bot fires a MARKET order on the venue AND the opposite MT5 market
# order AT THE SAME TIME (the hedge goes through the event hedger the moment
# the venue order is sent, not when its fill comes back). The basis it
# judges is the EXECUTABLE one: a buy pays the venue ask and sells MT5 at
# the bid, a sell takes the venue bid and buys MT5 at the ask. If one leg is
# refused, the other stands: quotes come down (hedge_ok) and the
# reconciler's re-check (RECONCILE_RECHECK_DELAY_S) fixes the exposure from
# both legs' real positions. Needs a venue connector that trades market
# orders (atjte.clients.gateway.MT5VenueClient) and HEDGE_MODE = 'event'.
# Dry run (LIVE_TRADING = False) PAPER-TRADES: each fire is simulated at both
# legs' touch, the paper position drives the grid, and every paper pair is
# logged and appended to report/paper_trades.jsonl.
# 'ioc' (2026-11-30) rests nothing either: when an order's basis trigger
# arms, the bot sends an IOC LIMIT at the level's OWN price (k x hedge bid +
# level for a buy) for what the level still needs. It takes every depth of
# the book at that price or better, never past it, and the venue cancels the
# rest. Nothing is hedged at the fire: each fill reaches the event hedger
# from the fills stream, like a resting order's (a hedge with a big minimum
# - one SIL contract - carries fills until HEDGE_THRESHOLD_UNITS is owed).
# A level fires again only once its last IOC is settled and the trigger
# re-arms. Needs a gateway that sends IOC (Hyperliquid, the CCXT gateway).
# A dry run paper-trades the book's depth at the level price or better.
EXECUTION_MODE = 'limit'

# --- End-of-day close (EXECUTION_MODE 'market'; None = off) ---
# At this time every day ('HH:MM' UTC, or 'HH:MM Area/City' in that zone's
# clock, e.g. '22:30 Europe/Prague') the bot closes its position in ROUNDS:
# one market pair per round (the venue leg and the opposite MT5 leg), each
# the order size (ORDER_VOLUME / one grid level), regardless of the basis.
# After EVERY round it re-reads both legs and goes on only when the venue
# position moved by the round's size and the MT5 hedge still matches it; a
# round that does not check out within EOD_ROUND_TIMEOUT_S stops the close
# (the reconciler repairs the hedge, a person looks). From the close time
# no new entries are opened until the MT5 symbol's daily break is over (the
# first reopen after the close; EOD_RESUME_MAX_H at the latest). Choose a
# time that leaves the rounds room before the hedge market's daily break
# (IC XAUUSD: about 22:58-00:01 Prague).
EOD_CLOSE_AT = None
EOD_ROUND_TIMEOUT_S = 10.0
EOD_ROUND_DELAY_S = 5.0    # at least this long between two rounds' orders (s)
EOD_RESUME_MAX_H = 3.0
# The hedge market's daily ROLLOVER (same format; None = the close time +
# 30 min) - what the close exists to avoid. Closing rounds run from
# EOD_CLOSE_AT until the rollover, also on a bot started late (22:45 still
# closes); past the rollover nothing is closed. Entries are held from the
# close time until the hedge symbol TICKS after the rollover (its daily
# break is over), which a freshly started bot sees on its first tick.
EOD_ROLLOVER_AT = None
# What the hedge writes in the MT5 order's comment field — what you read in
# the terminal's Trade/History tabs beside each ticket. Empty = "hedge
# <market> <strategy key>" ("hedge XYZ-EUR grid"); None = no comment at
# all (an empty field). MT5 truncates the comment at 31 characters, and some
# brokers overwrite it entirely; MT5_MAGIC, not this, is what the bot
# identifies its own book by, so a broker that rewrites it costs nothing.
MT5_COMMENT = ""
# The same for an MT5 QUOTE leg (EXCHANGE_ID 'mt5'): what its market orders
# carry in the comment field. Empty = "quote <market> <strategy key>", None =
# no comment at all; its
# own magic, not this, is how the bot knows the quote leg's tickets. Wins
# over VENUE_CLIENT_OPTIONS['comment']. Ignored on any other Quote exchange.
MT5_QUOTE_COMMENT = ""
# An MT5 QUOTE leg's inherited book: other magics whose tickets on
# SYMBOL_VENUE (its terminal) COUNT as this bot's quote position — what
# MT5_ADOPT_MAGICS is for the hedge. Without them, tickets under another
# magic are invisible to the bot, and a LIVE start is REFUSED while any are
# open (2026-10-27: the strategy ID edited to an old deployment's magic, the
# quote leg read flat, and the startup "corrected" by closing a real hedge).
# Read, never closed by close-by. e.g. [77016]. Ignored off an MT5 quote leg.
MT5_QUOTE_ADOPT_MAGICS = []

# --- Reconcile (venue position vs MT5 exposure) ---
# Every RECONCILE_INTERVAL_S: compare the venue's position with the MT5
# hedge. On a discrepancy >= RECONCILE_TOLERANCE_UNITS, wait
# RECONCILE_RECHECK_DELAY_S, check again, and only if it persists send the
# fixing hedge. Then wait a full interval before the next check.
RECONCILE_INTERVAL_S = 900.0     # 15 minutes
RECONCILE_RECHECK_DELAY_S = 15.0
# In VENUE units, so a fixed number means very different exposure per
# market: 1 unit is one XAUUSD min lot but ~157 JP225 lots. None (the
# default) = one MT5 min lot, read from the terminal at start.
RECONCILE_TOLERANCE_UNITS = None  # >= one broker min lot in base units; None = one MT5 min lot
# The reconciler is the SAFETY NET: on a healthy bot every fill is hedged at
# once and its 15 s re-check finds parity. This many FIXES IN A ROW (a drift
# that persisted its re-check, with no clean parity read in between) means
# the bot's own hedging is wrong -- a hedge booked that never filled, a size
# mismatch, something else moving the MT5 book -- and more automatic
# hedging is the danger (2026-11-01: the reconciler and the event hedger
# traded 0.03 lot back and forth across a 20-pip spread). The last fix is
# sent, then the bot HALTS: quotes stay down and the reconciler stops
# hedging until the bot is restarted. 0 = off.
# Only a fix that traded counts, and not one that made good a fill's hedge
# the broker REJECTED (same side, no more lots than were refused): the cause
# is known and that order certainly did not execute. A hedge that timed out
# or lost its connection may have filled, so its repair does count.
MAX_RECONCILE_FIXES = 3
# An ALARM when the exposure has been out of parity this long (seconds): the
# venue leg is open and MT5 does not offset it -- every hedge refused, a
# terminal down. The bot logs an ERROR, sets last_error and publishes
# `unhedged` (the panel's alerts and status bar say it). It changes no
# trading: quotes are already down, and the reconciler keeps trying -- the
# reconciler is what repairs it, so halting it would only make it last.
# Clears on the first parity read in tolerance. 2026-11-04: a member's hedge
# was refused for 2 h with nothing louder than a log line. 0 = off.
MAX_UNHEDGED_S = 300.0

# --- Basis trigger (ON by default; sample_project-style signal entries) ---
# True (the default) = an order is SUBMITTED only while
# the rolling BASIS_WINDOW_S average of the side-aware basis has crossed the
# order's spread level (buy: venue bid − MT5 bid must average AT/BELOW the
# level; sell: venue ask − MT5 ask must average AT/ABOVE it) — the quote then
# goes in maker-clamped near the touch and is pulled once the average
# retreats past the level by BASIS_RELEASE (hysteresis, so top-of-book
# wiggle can't chatter it on/off). Fail-safe: no fresh full-window average
# (feed stale, session just reopened, warm-up) means no orders.
# False = classic quoting: the desired orders rest at their levels around
# the clock and chase them.
BASIS_TRIGGER = True
BASIS_WINDOW_S = 5.0        # rolling basis-average window (s)
BASIS_RELEASE = 0.25    # pull the quote once avg is this far back inside
# The release as a fraction of the grid interval instead (grid / grid futures
# only): an armed quote is pulled once the average is this ratio x GRID_STEP
# back inside — 0.25 = a quarter step. It follows the step, also a bps step
# re-anchored daily. None = BASIS_RELEASE in spread points.
BASIS_RELEASE_STEP_RATIO = None
# The longest one order may rest (s, from when it was placed; re-pricing it
# by amend does not restart the clock). Past it the order is cancelled and
# disarmed, and it comes back only once a FRESH basis window - every sample
# taken after the cancel, BASIS_WINDOW_S of them - is through its level
# again: a quote that sat on the book while the market drifted is not left
# there to be picked off. The margin de-risk exit is not affected. None = off.
MAX_QUOTE_AGE_S = None
# What ARMS an order: 'avg' = the window's average is through the level (as
# above); 'min/max' = the WHOLE window is - a buy only when the HIGHEST bid
# basis of the last BASIS_WINDOW_S is at/below its level, a sell only when
# the LOWEST ask basis is at/above it. A blip (a stale MT5 quote while CME
# moves: GC 2026-10-14 07:48, IC 1.9 s old) can drag an average through the
# level; it never holds the whole window. Stricter, so fewer and later
# fills. Once armed, the order is released on the AVERAGE as before
# (BASIS_RELEASE back inside), so it does not flicker on one tick.
BASIS_TRIGGER_MODE = 'avg'
# 'mid+live' = the trend AND the price: an order arms only while BOTH the
# BASIS_MID_WINDOW_S average of the MID-MID basis (venue mid - k x hedge mid)
# AND the current side basis of the latest sample (what the order trades
# at, BASIS_MODE's buy / sell basis) are at/through its level - a buy while
# both are at/below it, a sell while both are at/above it. Held while both
# stay within BASIS_RELEASE of the level. The short BASIS_WINDOW_S window
# still has to be live (fail-safe); its average and extremes are not used.
BASIS_MID_WINDOW_S = 60.0   # 'mid+live': the mid-mid basis average's window (s)
# The LIVE check on top of the basis average: an order arms (and stays up)
# only while the venue's touch, hedged at market, is ALSO through its level
# right now - buy: venue bid - k x hedge bid <= level, sell: venue ask -
# k x hedge ask >= level (the limit + market basis, whatever BASIS_MODE the
# average uses). It goes up only with the live basis THROUGH the level and
# stays up until the live basis is back inside by more than the release
# (BASIS_RELEASE / BASIS_RELEASE_STEP_RATIO, as the average's): strictly at
# the level, a live basis wobbling across it pulled and re-placed one order
# 23 times in 16 s (GC, 2026-11-17). False = off.
BASIS_TRIGGER_LIVE = False
# Which prices the basis trigger's samples are made of — what the trigger
# compares with each level (k = HEDGE_RATIO, "hedge" = the MT5 leg):
#   'limit-market'  (the default) a resting LIMIT quote hedged at market:
#                   buy  basis = venue bid - k * hedge bid
#                   sell basis = venue ask - k * hedge ask
#   'market-market' a MARKET order on both legs (EXECUTION_MODE 'market'):
#                   buy  basis = venue ask - k * hedge bid
#                   sell basis = venue bid - k * hedge ask
#                   -- the spread a pair actually executes at
#   'mid-mid'       both sides = venue mid - k * hedge mid
BASIS_MODE = 'limit-market'

# --- Limit-price optimisation off the basis average (None = off) ---
# An order (entry or exit) whose spread level the rolling BASIS_WINDOW_S
# average has already gone THROUGH — a buy at −8 while the 5 s bid basis
# averages −10, or a take-profit sell at −6 while the ask basis averages −4
# — would be priced beyond the market: the post-only clamp then parks it at
# the touch and it chases the top of the book tick by tick. With the offset
# set, such an order is priced a fixed distance inside the recent market
# instead:
#     buy:  average + OPTIMIZE_LIMIT_OFFSET   (−10 + 0.25 = −9.75)
#     sell: average − OPTIMIZE_LIMIT_OFFSET   (−4 − 0.25 = −4.25)
# still maker-clamped, so it fills on the next wiggle at a spread near the
# average. Never past the level itself (an average barely through keeps
# the level), so every fill is at/better than the strategy's level; no
# fresh average = the level. USD per base unit of spread.
OPTIMIZE_LIMIT_OFFSET = None
# Whether a TAKER-allowed order (ALLOW_TAKER_ENTRY / ALLOW_TAKER_EXIT) is
# optimised too. False = a taker order is always priced AT its level: once
# the market is through it, it crosses and fills there, instead of asking
# the average's better price and waiting for the spread to come back to it.
# Maker orders are optimised either way.
OPTIMIZE_LIMIT_TAKER = True
# Minimum distance (venue PRICE points, not spread points) a resting maker
# order keeps from the OPPOSITE side's top of book: a sell never below
# best bid + this, a buy never above best ask − this. A level already
# through the market is clamped here instead of to one tick inside the
# opposite side (e.g. a sell priced at 3,500 with the best bid at 3,550 and
# MIN_TOB_SPREAD = 0.2 rests at 3,550.2, not 3,550.1). Rounded UP to the
# venue's tick; never less than one tick. A level further from the book
# than this is left where it is. Taker orders and the de-risk exit (priced
# at the touch) are not affected. None = one tick (the old behaviour).
MIN_TOB_SPREAD = None
# Rest only AT the top of the venue's book: a buy only while its price is
# at or above the best bid (it is the best bid, alone or joined) or pinned
# at the MIN_TOB_SPREAD edge (best ask - that gap, as close as it may go);
# a sell mirrored. An order that would sit BEHIND the touch - filled only
# once the market has moved through it, the fills most exposed to adverse
# selection - is cancelled / not placed. Taker orders and the margin
# de-risk exit are not affected. False = off.
QUOTE_AT_TOB_ONLY = False
# Seconds after ANY fill during which NO order is quoted - entries and exits
# alike (resting ones are cancelled, none placed); the margin de-risk exit is
# exempt. Stops the bot re-offering into the sweep that just filled it (GC
# 2026-10-14 12:13: an exit and the next entry rest at the same price; a
# buyer took the exit, the bot re-offered the entry at the pre-move price and
# was swept again 0.17 below its level). None/0 = off.
MIN_ORDER_INTERVAL_S = None
# The smallest order the bot sends (base units, 2026-12-02), on top of the
# venue's own minimum: an entry, or the free-balance trim of one on spot, that
# comes out smaller is not placed. An exit smaller than this still goes out
# when it closes the WHOLE position (else a residue below it could never be
# closed), and the de-risk exit is never held by it. None = the venue's minimum.
MIN_ORDER_UNITS = None

# --- Price reference (EXPERIMENTAL) ---
# What the quotes are PRICED off: 'mt5' (default) = the MT5 tick, as always;
# 'ibkr' = IBKR's own quote for the hedge instrument (REF_SYMBOL, e.g. IBKR's
# spot XAUUSD), which updates more often and earlier than the MT5 broker's
# feed on this server. The HEDGE is always MT5 - only the price the levels
# are measured against changes. The IBKR mid is put in MT5 terms by a rolling
# median of (MT5 mid - IBKR mid) over REF_OFFSET_WINDOW_S, and the MT5 half
# spread is added back side-aware (a buy is hedged at the MT5 bid, a sell at
# the ask). Nothing is quoted until REF_OFFSET_MIN_S of that offset has been
# measured, nor while the reference is down or unchanged for REF_STALE_S -
# quotes come down, never a silent fall-back to MT5 pricing. Needs an IBKR
# venue (EXCHANGE_ID 'ibkr') whose gateway lists REF_SYMBOL (gateway.json
# contracts: {"symbol": "XAUUSD", "exchange": "SMART", "sec_type": "CMDTY"}).
# Back to the normal behaviour: PRICE_REFERENCE = 'mt5' and restart the bot.
PRICE_REFERENCE = 'mt5'
REF_SYMBOL = 'XAUUSD/USD'
REF_OFFSET_WINDOW_S = 300.0
REF_OFFSET_MIN_S = 60.0
REF_STALE_S = 30.0
# 'databento' (2026-12-01): the quotes are priced off a DATABENTO gateway's
# quote of REF_SYMBOL (a CME contract, e.g. '6EH7'), on any Quote exchange,
# through a read-only lease on that gateway (REF_GATEWAY_PORT; the bot reads
# only its loopback token, db_gateway_token). The same offset, warm-up and
# staleness rules as 'ibkr'; the offset also absorbs a future's carry.
# REF_INVERSE = True prices off 1 / the quote, bid and ask swapped (CME's
# euro future is USD per EUR; OKX's USDC/EUR is EUR per USD).
REF_GATEWAY_PORT = 5670
REF_INVERSE = False

# --- Spread entry window (absolute; None on an edge = that edge open) ---
# NEW entries on BOTH sides rest only while the live mid-spread (venue mid −
# MT5 mid, USD per base unit) sits inside the window
#     BUY_MAX_SPREAD <= spread <= SELL_MIN_SPREAD
# — the strategy's normal regime, in which it goes long AND short off the
# bands. Outside it (basis blown out, a feed off) no new exposure is added
# either way; exits are NEVER gated. Both None = off (the default). This is
# an ABSOLUTE window on the instantaneous spread — distinct from
# BASIS_TRIGGER, which gates each order against its OWN band level using the
# rolling side-aware basis; when both are on an entry must pass BOTH. The
# names are historical (they were per-side cuts once): BUY_MAX_SPREAD is the
# window's floor, SELL_MIN_SPREAD its ceiling. Startup logs the window, the
# bot logs every open/close transition, the heartbeat carries ``spread_gate``.
BUY_MAX_SPREAD = None
SELL_MIN_SPREAD = None

# --- Funding gate (PERPETUAL ONLY; None = off) ---
# Perps fund periodically (hourly on Kraken Futures, 8-hourly on most
# others); the ws ticker carries the current RELATIVE funding rate (fraction
# of notional per funding period, positive = longs pay shorts) where the
# venue publishes it, and the engine falls back to a REST funding read where
# it does not. With a cap set, NEW entries on the side that would PAY are
# dropped while |rate| exceeds it: long entries while rate > +cap, short
# entries while rate < −cap. Exits are never gated. Unknown rate fails safe:
# entries dropped. Ignored entirely on a spot market.
FUNDING_RATE_MAX_ABS = None      # e.g. 0.0002 = 2 bp per funding period

# --- Oracle basis filter (new entries only) ---
# The ORACLE BASIS = the venue's oracle price − the reference price (k × the
# MT5 mid), in spread points, averaged over BASIS_WINDOW_S — where the venue's
# own oracle puts the fair spread. With the filter on (the rule of the
# atj-hyperliquid-arbitrage bot) a BUY entry rests only at or below it and a
# SELL entry only at or above it: never buy above, or sell below, the oracle's
# fair value. ORACLE_BASIS_MAX adds an optional symmetric limit: no entries at
# all while |oracle basis| > it (None = not used). Exits are never gated. On
# but no oracle price known (a venue without one, or none received yet):
# entries dropped (fail-safe). Hyperliquid publishes it on the ticker (oraclePx).
ORACLE_BASIS_FILTER = False
ORACLE_BASIS_MAX = None          # spread points, e.g. 0.002 on xyz:EUR

# --- Exposure (perpetuals) ---
# LEVERAGE / MARGIN_MODE are SET on the venue once at bot start, through the
# gateway (Hyperliquid updateLeverage; a refusal — e.g. switching the mode
# with a position open — is logged, not fatal). 1x unless set; None = leave
# the account's.
LEVERAGE = 1                     # whole number, e.g. 5
MARGIN_MODE = "isolated"         # "isolated" | "cross"
# Dynamic caps: with DYNAMIC_ALLOCATION on and ALLOCATION_PCT set, the
# position is capped at
#   min(quoting equity, hedging equity in USD) × ALLOCATION_PCT / 100
#   × LEVERAGE / quoting mid       (base units, each side)
# recomputed every ALLOCATION_REFRESH_S — the % of the smaller account that
# may be committed as margin. The fixed caps (MAX_POSITION_UNITS /
# MAX_SHORT_UNITS) still apply on top. No entries until the first recompute.
# None = off (the fixed caps alone). On a GRID the cap also sizes the levels:
# each level's exposure = the cap / GRID_LEVELS rounded to the nearest MT5
# lot step, replacing GRID_LEVEL_UNITS (the full grid spans the allocation
# to within half a lot step per level).
DYNAMIC_ALLOCATION = False       # True = the dynamic caps below are in force
ALLOCATION_PCT = None            # e.g. 25 = a quarter of the smaller account
ALLOCATION_REFRESH_S = 60.0
# The ACCOUNT-WIDE ceiling, as a % of the QUOTING venue account's margin
# equity. ALLOCATION_PCT is per STRATEGY and each bot computes it in its own
# process from the same equity figures, knowing nothing of the others: four
# strategies at 70% each are entitled to 280% of the account, and nothing
# summed them (measured 2026-12-01: 290% allocated across four bots, the
# Hyperliquid account 92% margin-utilised). This caps the TOTAL.
#
# An ENTRY GATE, not a smaller allowance: before each entry the bot reads the
# account's margin ALREADY IN USE by every strategy on it (the quoting venue's
# own account-wide figure, so no cross-process coordination) and the entry is
# NOT SENT when
#
#   margin in use + this entry's margin (size x price / LEVERAGE)
#       > min(quoting equity, hedging equity USD) x ACCOUNT_ALLOCATION_PCT/100
#
# An entry that fits goes out whole; nothing is resized. Exits always run and
# an open position is never force-reduced. Independent of DYNAMIC_ALLOCATION.
# A figure the venues do not report leaves it unenforced (logged once).
# None = off. 100 = the account may be fully used but not over-used.
ACCOUNT_ALLOCATION_PCT = 100.0

# --- Session / staleness gate ---
# A CFD stops ticking when its market is closed (nights/weekends). If the
# MT5 quote hasn't changed for this long the bot cancels its crypto quotes and
# idles (no reference price -> no quotes, and no new exposure while the hedge
# venue is closed).
MT5_STALE_S = 300.0
# The PRICING gate: while the MT5 quote has not changed for longer than
# this (s), nothing rests on the venue — entries and exits alike, resting
# ones cancelled — since every level is priced off that quote. A terminal
# or broker that freezes for seconds while the venue moves would otherwise
# leave bids priced off a stale reference to be picked off (MGC,
# 2026-11-17 13:00 UTC: IC Markets froze ~5 s, two entries filled 0.3-0.7
# through their level). Hedging is not affected, nor the margin de-risk
# exit. A quiet CFD may not tick for a second: set it above its normal
# tick gap. None = off (MT5_STALE_S alone: the closed-market idle).
MT5_QUOTE_MAX_AGE_S = None
# The MT5 HEALTH gate: every MT5_HEALTH_INTERVAL_S the terminal is asked
# whether it can take a hedge — connected to the broker, Algo Trading on, the
# account allowed to trade by expert advisors, still the SAME account — and
# every MT5_HEALTH_RETRY_S while it cannot. Unfit = quotes down at once, with
# the reason; a LIVE start on an unfit terminal is refused. (~0.4 ms a check,
# measured; the login is also checked before every single hedge.)
MT5_HEALTH_INTERVAL_S = 5.0
MT5_HEALTH_RETRY_S = 1.0

# --- Limit unit: SUPERSEDED (2026-10-19) — write the unit into the value ---
# A limit is an amount as a plain number (2500) or a percentage as '2%': of the
# day's capital (Quote + Hedge equity, taken once per risk day) for the daily
# loss and volumes, of the account it guards (taken once per day) for a margin
# floor or liquidation threshold. Any other unit stops the bot at start.
# The OLD strategy-wide switch below still makes the plain numbers of an
# older file percentages (the bot says so at start):
# "abs" (default): MAX_DAILY_LOSS_USD and the margin floors below are amounts,
# as written (USD / the venue's quote / the MT5 account currency).
# "pct": they are PERCENTAGES —
#   MAX_DAILY_LOSS_USD: of the strategy's capital (venue equity + MT5 equity in
#     USD), taken once per risk day (at the day's first reading);
#   MIN_VENUE_AVAILABLE_MARGIN_USD, DERISK_VENUE_AVAILABLE_MARGIN_USD: of the
#     venue account's margin equity;
#   MIN_MT5_FREE_MARGIN_OPEN, DERISK_MT5_FREE_MARGIN: of the MT5 equity.
# Margin levels, the liquidation distance and the safety factor are already
# percentages / ratios and do not change.
RISK_UNIT = "abs"

# --- Margin / soft risk gates (block NEW entries; exits keep running) ---
BALANCE_REFRESH_S = 60.0         # how often (s) to poll margins/positions
# % — block entries when MT5 margin level drops below; 0 = off, the default
# since 2026-10-19: the Hedge entry floor is MIN_MT5_FREE_MARGIN_OPEN (the
# panel no longer shows this row; a value in a strategy file still applies)
MIN_MARGIN_LEVEL_MT5 = 0.0
MIN_MT5_FREE_MARGIN_OPEN = 1000.0  # account ccy — block entries below this MT5 free margin
# PERPETUAL ONLY — quote-currency margin head-room floor on the crypto venue.
# On spot the equivalent guard is the account's free balance, which bounds
# every entry through the sizing path instead of through a gate.
MIN_VENUE_AVAILABLE_MARGIN_USD = 100.0
# SPOT ONLY — block NEW entries while the free QUOTE balance (USD, USDC, …)
# on the venue is below this; 0 = off. (Entries are also sized to the free
# balance through the sizing path; this is the hard floor under it.)
MIN_QUOTE_FREE_OPEN = 100.0
# SPOT ONLY — None = cash spot, the only mode the funds gates and the
# "cannot sell more than the base" floor are built for. A number opens the
# venue's margin trading instead (passed as the order's leverage).
VENUE_LEVERAGE = None
# Pre-place check, PERPETUALS: an ENTRY is BLOCKED when its margin —
# notional / LEVERAGE (the market's initial-margin rate when LEVERAGE is
# None) x this factor — exceeds the account's available margin. The
# available margin is account-wide (every strategy's positions netted out),
# so strategies sharing an account block each other's entries once it is
# used up. 1.0 = the sample project's rule.
PLACE_MARGIN_SAFETY = 1.0
# Pre-place sizing, SPOT: a buy is shrunk to the free quote balance divided
# by this factor (head-room for fees and a moving price); a sell can never
# exceed the free base balance.
SPOT_FUNDS_SAFETY = 2.0
# When the venue rejects an ENTRY for insufficient margin, place no new
# entries for this many seconds (exits are unaffected). The pre-place check
# can judge an order affordable that the venue does not — strategies sharing
# one margin account spend the same head-room — and without a pause the bot
# re-sends the same order every pass. 0 = no pause.
MARGIN_REJECT_PAUSE_S = 60.0
# Manual master switch: True = the bot only reduces existing exposure. Flip
# it in a strategy's own settings file to wind that strategy down.
CLOSE_ONLY = False
# Fee guard (2026-12-01): True = the first Quote-exchange fill that carries a
# FEE (any amount above 0, maker or taker) turns the bot close-only — it
# writes close_only.signal with the fill and the fee as the reason: no new
# entries, exits / hedging / reconcile go on, and it holds across restarts
# until the file is deleted (the panel shows it). For a pair traded only
# while it is fee-free (OKX USDC/EUR maker). A rebate (fee below 0) is not a
# commission and passes. False = off.
CLOSE_ONLY_ON_VENUE_FEE = False

# --- Daily limits (sticky for the rest of the day; None/0 = off) ---
# REQUIRED for a LIVE start (2026-10-19): the max daily loss and a volume cap
# on each exchange (MAX_DAILY_VOLUME_USD, or both per-exchange caps) — a live
# bot refuses to start with either off. A dry run starts without them.
# Measured on the bot's OWN trading (atjte.engines.arb.risk), MARKED TO MARKET
# (2026-10-19; realized only before): today's realized PnL — the closing
# fills of both legs (average-cost, USD per base unit), each funding period
# that settles, the venue's fees on the bot's fills and the MT5 commission +
# swap on its hedge deals — PLUS the open position's move since the day
# began (both legs at the bot's own prices, accrued funding included). An
# open drawdown trips it as it happens; a position carried across midnight
# counts only today's move (its unrealized at the day roll is the
# baseline). A leg that cannot be priced keeps the last priced move. Breaching a limit
# puts the strategy into CLOSE-ONLY (exits keep quoting, no new entry) until
# the day rolls; a PnL that recovers does NOT re-open the book.
# Volumes are traded notional in USD per venue (crypto fills / MT5 hedge
# executions), so the caps also bound the hedging cost of a bad day.
# The day boundary is midnight in the ACP timezone (the workspace's, set on the
# panel's Settings page — atjte.clock). LEGACY, only when none is set: True = UTC
# midnight, False = the machine's local midnight.
RISK_DAY_UTC = False
MAX_DAILY_LOSS_USD = None            # today's PnL <= -this -> close-only for the day (REQUIRED live)
# Max drawdown in a day (2026-12-02): close-only for the rest of the day
# once today's PnL (the figure MAX_DAILY_LOSS_USD reads: realized + the
# open position's move) falls this far below the day's HIGH - the highest
# PnL seen today, the day's start included. USD, or '1%' of the day's
# capital (both accounts' equity in USD at the day's start). Deposits,
# withdrawals and an idle balance's FX move do not count. None = off.
MAX_DAILY_DRAWDOWN_USD = None
# ONE daily volume cap for both exchanges: either exchange's notional traded
# today >= this -> close-only. The per-exchange names below override it for
# that exchange only (None = the shared cap).
MAX_DAILY_VOLUME_USD = None
MAX_DAILY_VENUE_VOLUME_USD = None    # crypto notional traded today >= this -> close-only
MAX_DAILY_MT5_VOLUME_USD = None      # MT5 hedge notional traded today >= this -> close-only
# The caps never block a hedge (close-only must still hedge its exits),
# with ONE exception: a RECONCILER fix that would take today's hedge
# notional past the hedge cap is not sent, and the bot HALTS until restarted
# -- the safety net trading past the day's budget is the suspect trade
# (2026-11-01: the reconciler and the event hedger traded 0.03 lot back
# and forth every cycle).

# --- Trading blackouts: market opens / rollover and scheduled events ---
# Inside a blackout the bot rests NO quotes at all (not "close-only": an exit
# left hanging through a release is exactly what these windows exist to
# avoid). Everything that protects existing exposure keeps running — a fill
# that lands a second before is still hedged, reconcile and the margin gates
# continue — and the position is left hedged, never flattened. The margin
# de-risk exit below out-ranks a blackout: an emergency exit is never held up
# by the calendar.
#
# 1) SESSION_REOPEN_BLACKOUT_MIN — the one that needs no schedule: after the
#    MT5 quote has been frozen (market closed, a broker halt) and starts
#    ticking again, quotes are held for this long. Catches every open —
#    including the Sunday one — and the wild first prints of the reopen.
#    0 = off.
SESSION_REOPEN_BLACKOUT_MIN = 2.0
# 2) DAILY_BREAKS — times of day that recur, in BLACKOUT_TZ wall clock
#    (so a DST zone follows the clock): the MT5 daily rollover, a session
#    open, a fixing. Each entry is
#        "HH:MM"                              (uses the default window)
#        ("HH:MM", "label")
#        ("HH:MM", before_min, after_min)
#        ("HH:MM", "label", before_min, after_min)
#    e.g. [("23:58", "MT5 rollover", 2, 5), ("00:00", "CME open")]
# 3) MACRO_EVENTS — one absolute moment each, same shapes with a
#    "YYYY-MM-DD HH:MM" head: [("2026-09-05 12:30", "US NFP"),
#    ("2026-09-10 12:30", "US CPI", 5, 10)]. Past events never fire again.
# A mis-typed entry or an unknown timezone raises AT STARTUP — a schedule
# that silently does nothing is worse than no schedule.
# IANA name every entry below (and the sessions, the holidays) is read in;
# None = the ACP timezone (the panel's Settings page — atjte.clock), the
# machine's local time when ACP has none
BLACKOUT_TZ = None
BLACKOUT_BEFORE_MIN = 2.0        # default minutes BEFORE the moment
BLACKOUT_AFTER_MIN = 2.0         # default minutes AFTER it
DAILY_BREAKS = []             # market opens / rollover (recurring)
MACRO_EVENTS = []                # scheduled macroeconomic releases (one-off)
# 4) Trading sessions — the hours of each weekday the bot may quote, in
#    BLACKOUT_TZ wall clock; outside them it is a blackout like the others.
#    None = no limit that day; "closed" (or "") = no trading that day; else
#    ranges "HH:MM-HH:MM, HH:MM-HH:MM" (24:00 allowed as an end — a session
#    over midnight is two ranges, one on each day).
SESSION_MON = None
SESSION_TUE = None
SESSION_WED = None
SESSION_THU = None
SESSION_FRI = None
SESSION_SAT = None
SESSION_SUN = None
#    SESSION_EXITS_OUTSIDE — outside the sessions above the bot is CLOSE-ONLY
#    instead of quiet: its exits keep resting (and fill, and are hedged), no
#    entry is placed. True = whenever outside the sessions; a string of
#    ranges "HH:MM-HH:MM, ..." = only then, Monday to Friday, in BLACKOUT_TZ
#    — the hours the HEDGE can still trade (GLD's extended hours with
#    outside-RTH limit hedges: '04:05-19:55' New York). Outside them it is
#    quiet as before. Every other blackout (a daily break, an event, a
#    holiday, a market open) still takes every quote down.
SESSION_EXITS_OUTSIDE = False
# 5) HOLIDAYS — dates the market is closed, in BLACKOUT_TZ: "YYYY-MM-DD"
#    (the whole day) or "YYYY-MM-DD HH:MM-HH:MM" (those hours), optionally
#    as (…, "label"): [("2026-12-25", "Christmas"), "2026-12-24 18:00-24:00"]
HOLIDAYS = []
# 6) MARKET_OPEN_BREAKS — no quotes around the major cash opens (Tokyo 09:00,
#    London 08:00, New York 09:30, each in its own clock, Monday to Friday):
#    MARKET_OPEN_BREAK_MIN before and after each.
MARKET_OPEN_BREAKS = False
MARKET_OPEN_BREAK_MIN = 5.0
# 7) The shared EVENTS calendar (<workspace>/data/events.csv, the panel's
#    Events page: holidays, early closes, CPI / NFP / central banks — each row
#    in its own timezone, tagged with the markets it affects). This strategy
#    pauses on the rows tagged with one of BREAK_MARKETS (or ALL), e.g.
#    "US EU"; None = the markets of SYMBOL_MT5 (US500 -> US, EURUSD -> EU US).
BREAK_MARKETS = None
#    BREAK_ASSET_CLASS narrows it: a row naming asset classes (an NYSE holiday:
#    Indices) pauses only strategies of one of them. None = the class of
#    SYMBOL_MT5 (US500 -> Indices, EURUSD -> FX, XAUUSD -> Commodities).
BREAK_ASSET_CLASS = None

# --- Spread unit: absolute price points or basis points ---
# SUPERSEDED (2026-10-19) — write the unit into the value: a price gap is
# price points as a plain number (1.5) or basis points of the quoting price
# as '12bps' (any other unit stops the bot at start). The OLD strategy-wide
# switch below still makes the plain numbers of an older file bps:
# "abs" (default): every price-gap setting below is in the pair's own
# price points, as written. "bps": they are basis points of the quoting
# price (1 bp = price / 10,000), so one template fits every instrument —
# GRID_STEP, GRID_CENTER, GRID_TAKE_PROFIT, BUY/SELL_SPREAD, the entry / exit
# spreads, BASIS_RELEASE, BUY_MAX / SELL_MIN_SPREAD, ORACLE_BASIS_MAX,
# OPTIMIZE_LIMIT_OFFSET, REQUOTE_MIN_MOVE. They are converted to points at
# the quoting mid (venue mid; HEDGE_RATIO x MT5 mid while it has none) once
# the bot has a price — nothing is quoted before — and re-anchored once a day:
# after the risk day rolls (ACP midnight), at the first break in quoting
# (a session break / blackout) within BPS_REANCHOR_WAIT_H hours, else then.
# BPS_REANCHOR_DRIFT_PCT (None = off) also re-anchors when the price has moved
# that far from the anchor.
SPREAD_UNIT = "abs"
BPS_REANCHOR_WAIT_H = 6.0
BPS_REANCHOR_DRIFT_PCT = None

# --- Margin de-risk: EXIT the position, not just stop entering (None = off) ---
# The panel calls these the LIQUIDATION THRESHOLD: Quote (the quoting
# exchange: available margin, distance to liquidation) and Hedge (the hedge
# account: margin level, free margin).
# Any threshold breached while a position is open arms a de-risk latch:
# every strategy quote comes down and the engine rests ONE reduce-only
# post-only order at the TOUCH (join the best bid to buy back a short / the
# best ask to sell a long), re-priced to the touch as it moves, until the
# position is flat — the MT5 hedge follows it down through the normal
# per-fill hedging, so both legs unwind together. The latch is STICKY UNTIL
# THE BOT IS RESTARTED (sample_project's _risk_latched): once flat the bot
# quotes nothing at all, because every figure that armed it recovers as the
# position is unwound and an automatic release would re-open into the same
# risk. Clearing it is a human's call — check the account, then restart.
# Deliberately conservative: a threshold whose figure could not be read does
# not arm it (a false flatten is itself a risk event) — a failed read
# already stops entries through the margin gate above.
DERISK_VENUE_AVAILABLE_MARGIN_USD = None  # USD — venue available margin floor (perp only)
DERISK_VENUE_LIQ_DISTANCE_PCT = None      # % — distance to the liquidation price (perp only), of:
# "entry" = the entry -> liquidation cushion still left (entry 10 from liquidation,
# mark 2 from it = 20%); "mark" = the distance in % of the mark price
LIQ_DISTANCE_BASE = "entry"
DERISK_MT5_MARGIN_LEVEL = None            # % — MT5 margin level floor (broker stop-out is well below)
DERISK_MT5_FREE_MARGIN = None             # account ccy — MT5 free margin floor
# IBKR ONLY — the account's EXCESS LIQUIDITY (equity − maintenance margin):
# below 0 IBKR liquidates at once, choosing the positions itself, and the
# figure is the WHOLE account's (a stock elsewhere in it spends it too). Checked
# now AND at IBKR's look-ahead (the excess at its next margin change: an
# overnight futures requirement, a stock's Reg T step). USD; RISK_UNIT pct = %
# of the account's net liquidation. None = off.
DERISK_VENUE_EXCESS_LIQUIDITY_USD = None
# PARTIAL de-risk: False (the default) = a threshold hit closes the WHOLE
# position, as above. True = close ONE order of the strategy's order size,
# then re-read the margin figures DERISK_CONFIRM_S (5 s) after that fill
# before the next one: still breached -> the next order, and so on; recovered
# -> the forced exit stops and what is left stays on, its strategy exits
# quoting as normal. Either way the bot stays CLOSE-ONLY until it is
# restarted (no new entry), so it cannot re-open into the risk. A breach
# later on arms the exit again (after the usual confirmation). A delivery
# close (CLOSE_BEFORE_DELIVERY_*) is never partial.
DERISK_PARTIAL = False
# --- How the liquidation-threshold exit closes (and close before delivery) ---
# LIQUIDATION_EXIT_MODE, one of:
# "maker-pegged": ONE reduce-only post-only order of the strategy's order
#    size (the whole position when that is smaller), pegged at the best price
#    on its side (a long sells at the best ask) and re-priced as it moves; once
#    it fills the next one rests, until flat — no slippage, no taker fee, but
#    it fills only when someone trades against it.
# "market-chunks" (was "chunks", still read): every EXIT_CHUNK_INTERVAL_S one reduce-only limit order that MAY
#    take liquidity, priced EXIT_MAX_SLIPPAGE_BPS from the Quote mid — it
#    fills what the book holds within that price, and what is left is
#    cancelled at once (never a market sweep). Its size is the smaller of the
#    position, the strategy's order size and EXIT_MAX_BOOK_SHARE of the book's
#    depth within that price (the gateway's book; without one, the order size
#    alone). The interval lets the book refill.
# The Hedge is closed fill by fill either way. A strategy in market execution
# mode (EXECUTION_MODE 'market') rests nothing: it always uses the chunks, as
# market orders of that size.
LIQUIDATION_EXIT_MODE = "maker-pegged"
EXIT_CHUNK_INTERVAL_S = 5.0    # s between two chunks
EXIT_MAX_SLIPPAGE_BPS = 25.0   # a chunk's price: at most this far from the mid (bp)
EXIT_MAX_BOOK_SHARE = 0.25     # a chunk: at most this share of the depth (None = off)
# A DATED FUTURE: close the position this many days before the contract's
# first delivery day (else its expiry) and rest no entry from then on — IBKR
# closes a physically delivered future itself ahead of delivery, at a time of
# its choosing. Calendar days; the exit is the liquidation threshold's (one
# reduce-only order at the touch, the Hedge following). None = off; a perpetual
# or spot market never delivers, so it does nothing there.
CLOSE_BEFORE_DELIVERY_DAYS = None
# ... or on a fixed DATE: from 'YYYY-MM-DD' (00:00 UTC) or 'YYYY-MM-DD HH:MM'
# (UTC) on, the same close through LIQUIDATION_EXIT_MODE and no entry. With
# both set, whichever comes first. A dated future only, like the days; None =
# off. An unreadable date stops the bot at start.
CLOSE_BEFORE_DELIVERY_DATE = None

# --- Error handling ---
MAX_CONSECUTIVE_ERRORS = 3   # after this many failed ticks: cancel quotes, back off
ERROR_BACKOFF_S = 30.0

# --- Tracked-position reconcile (bot_state pos_units vs the venue's position) ---
# ``pos_units`` is the bot's own traded net position (fill bookkeeping); it
# drives the heartbeat and, in a keyless dry run only, the position fallback.
# The venue's position is the truth and is what quoting and hedging use;
# every slow tick (and at startup) the engine compares ``pos_units`` with it
# and, on a breach, logs it loudly, flags it in the heartbeat, gates NEW
# entries (exits keep running), resyncs ``pos_units`` to the venue, and
# resumes once a re-check is clean.
POSITION_RECONCILE_INTERVAL_S = 300.0      # slow-cadence pos_units-vs-venue check
POSITION_RECHECK_S = 5.0                   # re-check sooner while a divergence is open
# In VENUE units like the hedge gates (warned about the same way when it is
# worth more than a few MT5 min lots); None = half an MT5 min lot.
POSITION_RECONCILE_TOLERANCE_UNITS = None  # |pos_units - venue position| above this = diverged

# --- Account (optional) ---
# The GATEWAY ACCOUNT this project trades: one of the accounts its gateway
# lists in gateway.json (whose keys sit in the gateway's own gateway.env).
# Blank = the gateway's "main". VENUE_CLIENT_OPTIONS['account'], when set,
# says the same and wins. Written by "+ New strategy" into project_settings.py.
ACCOUNT = ''

# --- Reporting (atjte.reporting) ---
# The bot is the one process holding the venue connections, so it is the
# one that writes what a dashboard shows: <strategy>/report/snapshot.json
# (account, position, orders, MT5 book — rewritten every REPORT_SNAPSHOT_S)
# and report/trades.jsonl (every venue fill + every MT5 deal on the hedge
# symbol, appended as they happen; the MT5 deal history is polled every
# REPORT_DEALS_S and right after a hedge). A dashboard reads those files
# and needs no venue key of its own.
REPORT_SNAPSHOT_S = 5.0
REPORT_DEALS_S = 30.0
