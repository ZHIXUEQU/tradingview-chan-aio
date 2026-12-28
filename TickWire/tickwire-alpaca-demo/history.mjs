import { AlpacaProvider } from 'tickwire';
import { SYMBOLS, requireKeys } from './symbols.mjs';

requireKeys();

// Usage:
//   node history.mjs                 # all timeframes, last 7 days
//   node history.mjs 2026-12-24      # all timeframes, one US trading day (ET)
//   node history.mjs 3m 2026-12-24   # one timeframe, one day
//
// 1m/3m/5m/15m/30m: native Alpaca bars (anchored at 09:30 ET).
// 1h/2h/4h: resampled locally from 30m, anchored at 09:30 ET,
//           because Alpaca native hour bars align to clock hours.
// 1d: aggregated locally from regular-session 30m bars only
//     (09:30-16:00 ET), excluding pre/post market.
const ALL_TIMEFRAMES = ['1m', '3m', '5m', '15m', '30m', '1h', '2h', '4h', '1d'];
const RESAMPLE_MINUTES = { '1h': 60, '2h': 120, '4h': 240 };
const args = process.argv.slice(2);
const day = args.find((a) => /^\d{4}-\d{2}-\d{2}$/.test(a));
const onlyTf = args.find((a) => ALL_TIMEFRAMES.includes(a));
const timeframes = onlyTf ? [onlyTf] : ALL_TIMEFRAMES;

let from, to;
if (day) {
  from = `${day}T00:00:00Z`;
  to = new Date(Date.parse(`${day}T00:00:00Z`) + 2 * 86_400_000).toISOString();
} else {
  to = new Date(Date.now() - 16 * 60_000).toISOString(); // stay >15m old for free SIP
  from = new Date(Date.now() - 7 * 86_400_000).toISOString();
}

const provider = new AlpacaProvider({ feed: 'sip', adjustment: 'raw' });
const etFmt = new Intl.DateTimeFormat('en-CA', {
  timeZone: 'America/New_York', hour12: false,
  year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit',
});

function etParts(ms) {
  const p = Object.fromEntries(etFmt.formatToParts(new Date(ms)).map((x) => [x.type, x.value]));
  return { date: `${p.year}-${p.month}-${p.day}`, minutes: Number(p.hour) * 60 + Number(p.minute) };
}

function regularSession(candles) {
  return candles.filter((c) => {
    const et = etParts(c.time);
    return (!day || et.date === day) && et.minutes >= 570 && et.minutes < 960; // 09:30-16:00 ET
  });
}

function resample(candles30m, bucketMinutes) {
  const out = [];
  let current = null;
  for (const c of candles30m) {
    const et = etParts(c.time);
    const rel = et.minutes - 570;
    const bucket = Math.floor(rel / bucketMinutes);
    const key = `${et.date}#${bucket}`;
    if (!current || current.key !== key) {
      current = { key, time: c.time, open: c.open, high: c.high, low: c.low, close: c.close, volume: c.volume };
      out.push(current);
    } else {
      current.high = Math.max(current.high, c.high);
      current.low = Math.min(current.low, c.low);
      current.close = c.close;
      current.volume += c.volume;
    }
  }
  return out;
}

function dailyFromRegular(candles30m) {
  const out = [];
  let current = null;
  for (const c of candles30m) {
    const et = etParts(c.time);
    if (!current || current.date !== et.date) {
      current = { date: et.date, time: c.time, open: c.open, high: c.high, low: c.low, close: c.close, volume: c.volume };
      out.push(current);
    } else {
      current.high = Math.max(current.high, c.high);
      current.low = Math.min(current.low, c.low);
      current.close = c.close;
      current.volume += c.volume;
    }
  }
  return out;
}

const cache30m = new Map();
async function get30m(symbol) {
  if (!cache30m.has(symbol)) {
    cache30m.set(symbol, regularSession(await provider.getCandles(symbol, '30m', { from, to })));
  }
  return cache30m.get(symbol);
}

for (const timeframe of timeframes) {
  console.log(`\n=== ${timeframe} ===`);
  let ok = 0;
  for (const symbol of SYMBOLS) {
    try {
      let candles;
      if (RESAMPLE_MINUTES[timeframe]) {
        candles = resample(await get30m(symbol), RESAMPLE_MINUTES[timeframe]);
      } else if (timeframe === '1d') {
        candles = dailyFromRegular(await get30m(symbol));
      } else {
        candles = regularSession(await provider.getCandles(symbol, timeframe, { from, to }));
      }
      const first = candles[0];
      const last = candles.at(-1);
      console.log([
        symbol.padEnd(5),
        `bars=${String(candles.length).padStart(4)}`,
        first ? `first=${new Date(first.time).toISOString()} O=${first.open}` : 'first=-',
        last ? `last=${new Date(last.time).toISOString()} C=${last.close} V=${last.volume}` : 'last=-',
      ].join('  '));
      if (candles.length) ok++;
    } catch (err) {
      console.log(symbol.padEnd(5), 'ERROR', err?.message || err);
    }
  }
  console.log(`${timeframe}: ${ok}/${SYMBOLS.length} symbols returned bars.`);
}
console.log(`\nDone. feed=sip range=${from}..${to}`);
