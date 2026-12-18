# CCXT gateway

One process per exchange owns the accounts (their API keys, one REST session
each, the websocket streams) and the orders for every bot that trades there;
the bots lease it over loopback and hold no key. For the venues without a
gateway of their own: Coinbase, Binance, Kraken spot over REST/websocket,
Kraken Futures over REST, OKX's perpetual swaps (REST + websocket orders).
See `atjte/src/atjte/gateways/ccxt/gateway.py`.

OKX: `atjte-gateway --new okx_main --venue okx` (= `--venue ccxt --exchange
okx`). Its key needs Read + Trade (never Withdraw) and its passphrase
(`okx_password`); the account must be in One-way position mode and a margin
account mode — the gateway checks both at its start and refuses otherwise.

Revolut X (`--exchange revolutx`): no API secret. Requests are signed with
an Ed25519 key pair the gateway makes for itself:
1. On the panel's Gateways page, New gateway → CCXT, exchange `revolutx`
   (Create needs no API key yet).
2. Highlight it and press **Generate keys**: the private key goes into this
   folder's `gateway.env` (`revolutx_private_key`) and never leaves it; the
   Detail pane shows the public key. **Copy public key**.
3. On Revolut X, make an API key from that public key (trading, never
   withdrawal), then paste the API key into the gateway's API key field and
   Save changes. Start the gateway.
A key made with `openssl genpkey -algorithm ed25519` can be pasted into
`revolutx_private_key` instead (the PEM's body, or the whole PEM on one line).
Generate keys again replaces the key: the API key made from the old public
key stops working. Revolut X is REST only (CCXT has no websocket client for it).

1. `atjte-gateway --new coinbase_main --venue ccxt --exchange coinbase` created this folder.
2. Fill `gateway.env` from `gateway.env.example` and the accounts in `gateway.json`.
3. Start it from the control panel's Gateways page, or `run_gateway.bat`,
   or `atjte-gateway coinbase_main`.
4. Point a strategy at it: `VENUE_CLIENT = 'atjte.clients.gateway.CcxtGatewayClient'`,
   `VENUE_CLIENT_OPTIONS = {'gateway_port': 5650, 'account': 'main'}`.
