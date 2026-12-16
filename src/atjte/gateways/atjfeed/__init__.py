"""The ATJ Feed gateway: market DATA only — a volume-weighted spot mid per
coin, aggregated live from the largest spot venues' public websockets
(Binance, OKX, Bybit, Coinbase, Bitget, Kraken, Gate, HTX, Hyperliquid),
served to bots as quotes (``BTC/USD``, ``BTC/USDC``, ``BTC/USDT``) over the
loopback wire every data gateway speaks. A bot reads it as a fair value
through :class:`atjte.gateways.atjfeed.client.FeedReference`."""
