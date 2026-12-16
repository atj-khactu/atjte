"""PROJECT settings of a SINGLE-EXCHANGE project (``atjte.engines.single``):
one venue, one market, no hedge leg. Every strategy folder under this
project's ``strategies/`` trades that market.

Three layers, the later winning: ``atjte.engines.single.base_settings``
(the engine defaults), this file (the identity below + any default this
project overrides), ``strategies/<name>/strategy_settings.py``. Literals
only: the control panel reads this file with an AST reader. The panel's
Import strategy writes the identity.
"""

# --- Engine ---
ENGINE = 'single'                # which atjte engine runs this project

# --- Identity (written by the control panel) ---
EXCHANGE_ID = 'okx'               # the venue (atjte.venues id): 'hyperliquid', 'okx', ...
SYMBOL_VENUE = 'BTC/USDT'              # its CCXT unified symbol: 'BTC/USDC:USDC'
MARKET_KIND = 'spot'             # 'spot' | 'swap' | 'auto'
UNIT_LABEL = 'BTC'               # what one base unit is called (display only)

# --- The gateway the bots lease (written by the panel) ---
ACCOUNT = 'main'
VENUE_CLIENT = 'atjte.clients.gateway.CcxtGatewayClient'
VENUE_CLIENT_OPTIONS = {'gateway_host': '127.0.0.1', 'gateway_port': 5651, 'account': 'main', 'dms_s': 60.0}
