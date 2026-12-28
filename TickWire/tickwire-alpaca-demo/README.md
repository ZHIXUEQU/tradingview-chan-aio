# TickWire + Alpaca demo

17 symbols by default: the 15 dry-run symbols + YINN + YANG.
Override with `SYMBOLS=AAPL,TSLA` if needed.

## Setup (Mac)

```sh
cd tickwire-alpaca-demo
npm install
export APCA_API_KEY_ID='your paper key id'
export APCA_API_SECRET_KEY='your paper secret key'
```

Do not paste the secret into chat. Paper keys are enough for market data.

## Historical candles (test now, market closed is fine)

```sh
node history.mjs                # last 7 days, 30m, SIP feed
node history.mjs 1m 2026-12-24  # one trading day, 1m, regular session only
node history.mjs 3m 2026-12-24  # one trading day, 3m
```

History uses TickWire `AlpacaProvider` with `feed: 'sip'`. On the free plan,
SIP history must end at least 15 minutes ago; next-morning offline pulls are fine.

## Live 1m -> local 3m resample (test during US market hours)

```sh
node live3m.mjs
```

Free-plan live data is the IEX feed only. The script subscribes to 1m bars for
all symbols over one WebSocket and aggregates them into 3m bars anchored at
09:30 America/New_York. A 3m bar is printed when the next bucket starts.

Note: TickWire `streamCandles` opens one WebSocket per symbol, but Alpaca's
free plan allows one WebSocket connection per account, so the live demo uses a
single multiplexed Alpaca WebSocket instead.
