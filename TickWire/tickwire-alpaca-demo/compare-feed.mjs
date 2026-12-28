import { requireKeys } from './symbols.mjs';
requireKeys();

const symbol = process.argv[2] || 'AAPL';
const day = process.argv[3] || '2026-12-24';
for (const feed of ['sip', 'iex']) {
  const url = new URL(`https://data.alpaca.markets/v2/stocks/${symbol}/bars`);
  url.search = new URLSearchParams({
    timeframe: '1Min', start: `${day}T14:30:00Z`, end: `${day}T21:00:00Z`,
    limit: '10000', feed, adjustment: 'raw', sort: 'asc',
  });
  const res = await fetch(url, { headers: {
    'APCA-API-KEY-ID': process.env.APCA_API_KEY_ID,
    'APCA-API-SECRET-KEY': process.env.APCA_API_SECRET_KEY,
  }});
  const body = await res.json().catch(() => ({}));
  const bars = body.bars || [];
  console.log(feed, 'status=' + res.status, 'bars=' + bars.length,
    'totalVolume=' + bars.reduce((a, b) => a + (b.v || 0), 0),
    'last=', bars.at(-1) || body);
}
