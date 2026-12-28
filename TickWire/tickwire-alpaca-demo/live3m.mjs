// Live 1m bars (IEX feed, free plan) aggregated locally into 3m bars,
// anchored at 09:30 America/New_York.
//
// Why not TickWire streamCandles here: it opens one WebSocket per symbol,
// while Alpaca's free plan allows a single WebSocket connection per account.
// This demo therefore uses one multiplexed Alpaca WebSocket for all symbols.
// TickWire is used in history.mjs for historical candles.
import { SYMBOLS, requireKeys } from './symbols.mjs';

requireKeys();

const buckets = new Map(); // symbol -> current 3m bucket
const etFmt = new Intl.DateTimeFormat('en-CA', {
  timeZone: 'America/New_York', hour12: false,
  year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit',
});

function bucketStartEt(ms) {
  const p = Object.fromEntries(etFmt.formatToParts(new Date(ms)).map((x) => [x.type, x.value]));
  const minutes = Number(p.hour) * 60 + Number(p.minute);
  const rel = minutes - 570; // minutes since 09:30 ET
  if (rel < 0 || rel >= 390) return null; // outside regular session
  return `${p.year}-${p.month}-${p.day} ${String(Math.floor((570 + Math.floor(rel / 3) * 3) / 60)).padStart(2, '0')}:${String((570 + Math.floor(rel / 3) * 3) % 60).padStart(2, '0')} ET`;
}

function onMinuteBar(bar) {
  const symbol = bar.S;
  const start = bucketStartEt(Date.parse(bar.t));
  if (!start) return;
  let b = buckets.get(symbol);
  if (!b || b.start !== start) {
    if (b) console.log(`${b.symbol.padEnd(5)} ${b.start}  O=${b.open} H=${b.high} L=${b.low} C=${b.close} V=${b.volume}  minutes=${b.minutes}`);
    b = { symbol, start, open: bar.o, high: bar.h, low: bar.l, close: bar.c, volume: bar.v, minutes: 0 };
    buckets.set(symbol, b);
  }
  b.high = Math.max(b.high, bar.h);
  b.low = Math.min(b.low, bar.l);
  b.close = bar.c;
  b.volume += bar.v;
  b.minutes++;
  console.log(`${symbol.padEnd(5)} 1m ${bar.t} C=${bar.c} V=${bar.v} -> 3m[${start}] C=${b.close} minutes=${b.minutes}/3`);
}

const ws = new WebSocket('wss://stream.data.alpaca.markets/v2/iex');
ws.addEventListener('open', () => console.log('WebSocket open, authenticating...'));
ws.addEventListener('message', (event) => {
  const msgs = JSON.parse(event.data);
  for (const msg of Array.isArray(msgs) ? msgs : [msgs]) {
    if (msg.T === 'success' && msg.msg === 'connected') {
      ws.send(JSON.stringify({ action: 'auth', key: process.env.APCA_API_KEY_ID, secret: process.env.APCA_API_SECRET_KEY }));
    } else if (msg.T === 'success' && msg.msg === 'authenticated') {
      ws.send(JSON.stringify({ action: 'subscribe', bars: SYMBOLS }));
      console.log(`Authenticated. Subscribed 1m bars: ${SYMBOLS.join(', ')}`);
    } else if (msg.T === 'subscription') {
      console.log('Subscription confirmed:', JSON.stringify(msg.bars || []));
    } else if (msg.T === 'b') {
      onMinuteBar(msg);
    } else if (msg.T === 'error') {
      console.error('Alpaca error:', msg.code, msg.msg);
    }
  }
});
ws.addEventListener('close', (e) => console.log('WebSocket closed:', e.code, e.reason || ''));
ws.addEventListener('error', (e) => console.error('WebSocket error:', e.message || e));
console.log('Connecting to Alpaca IEX stream... Ctrl+C to stop.');
