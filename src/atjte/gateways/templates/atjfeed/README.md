# ATJ Feed gateway

A DATA-ONLY gateway: it aggregates the largest spot venues' public websockets
(Binance, OKX, Bybit, Coinbase, Bitget, Kraken, Gate, HTX, Hyperliquid, Bitstamp)
into one volume-weighted mid per coin and serves it over loopback as quotes:

| symbol | what |
|---|---|
| `BTC/USD` | the aggregate, in USD |
| `BTC/USDC` | the same divided by the live USDC/USD rate |
| `BTC/USDT` | the same divided by the live USDT/USD rate |

`EUR` is a base too (`EUR/USD`, `EUR/USDC`, `EUR/USDT`): Kraken and Bitstamp EUR/USD and
the USDC/EUR and USDT/EUR books of OKX, Coinbase, Kraken, Bitstamp and Binance
(EURUSDC, EURUSDT). A book listed as USDC/EUR is turned over (1 / price) as it
arrives. EURC is a different asset and is not read.

Every market is put in USD with live USDT/USD and USDC/USD rates (Coinbase,
Kraken) and weighted by its own 24 h volume. A market is left out while its
quote is older than `stale_s`, crossed, without volume, under `min_vol_usd` of
24 h notional, or more than `outlier_bps` from the others' median.

A quote's `bid`, `ask`, `last` and `mid` are all the aggregate: a FAIR VALUE,
not a book. It goes out when it changes and at least once a second, so a bot
tells a quiet market from a dead feed by its age. It places nothing; a trading
client is refused. See `atjte/src/atjte/gateways/atjfeed/`.

1. `atjte-gateway --new "ATJ Feed Gateway" --venue atjfeed` created this folder
   (or the control panel's Gateways page: "+ New gateway" → ATJ Feed).
2. Pick the coins (`bases`) and venues in `gateway.json`. No key is needed.
3. Start it from the Gateways page, or `run_gateway.bat`, or
   `atjte-gateway "ATJ Feed Gateway"`.
4. A bot reads it with `atjte.gateways.atjfeed.client.FeedReference` (the
   `feed_maker` strategy type does; `cme_maker` measures a CME future against
   `EUR/USDC`).
