// Pure bar/time helpers shared by server.mjs and selftest.mjs.
// No network, no dependencies. All anchoring is America/New_York regular
// session (09:30-16:00 ET), matching history.mjs / live3m.mjs口径:
//   1/3/5/15/30  native Alpaca bars
//   60/120/240   resampled locally from 30m, anchored at 09:30 ET
//   D/1D         aggregated from regular-session 30m only; bar time is
//                00:00 ET of the trading day (matches the kline DB grid)
//   W/M          aggregated from daily bars; bar time is Monday / the 1st,
//                00:00 ET

export const SUPPORTED_RESOLUTIONS = new Set([
  '1', '3', '5', '15', '30', '60', '120', '240', 'D', '1D', 'W', 'M',
]);

export const RTH_OPEN_MIN = 9 * 60 + 30; // 570
export const RTH_CLOSE_MIN = 16 * 60; // 960

const etFmt = new Intl.DateTimeFormat('en-CA', {
  timeZone: 'America/New_York',
  hour12: false,
  year: 'numeric', month: '2-digit', day: '2-digit',
  hour: '2-digit', minute: '2-digit', second: '2-digit',
  weekday: 'short', timeZoneName: 'short',
});

const WEEKDAY = { Mon: 1, Tue: 2, Wed: 3, Thu: 4, Fri: 5, Sat: 6, Sun: 7 };

/** ET wall-clock parts for a UTC millisecond timestamp. */
export function etParts(ms) {
  const p = Object.fromEntries(
    etFmt.formatToParts(new Date(ms)).map((x) => [x.type, x.value]),
  );
  // hour can come back as "24" at midnight with hour12:false in some ICU builds
  const hour = Number(p.hour) % 24;
  return {
    date: `${p.year}-${p.month}-${p.day}`,
    year: Number(p.year), month: Number(p.month), day: Number(p.day),
    hour, minute: Number(p.minute), second: Number(p.second),
    minutes: hour * 60 + Number(p.minute),
    weekday: WEEKDAY[p.weekday] || 0,
    tzName: p.timeZoneName || 'ET',
  };
}

/** Offset (ET wall time minus UTC) in ms at the given instant. */
function etOffsetMs(ms) {
  const p = etParts(ms);
  const wallAsUtc = Date.UTC(p.year, p.month - 1, p.day, p.hour, p.minute, p.second);
  return wallAsUtc - Math.floor(ms / 1000) * 1000;
}

/** UTC ms for an ET wall-clock time: date "yyyy-mm-dd", minutes since ET midnight. */
export function etWallToUtcMs(date, minutes) {
  const [y, m, d] = date.split('-').map(Number);
  const guess = Date.UTC(y, m - 1, d) + minutes * 60_000;
  // One correction pass is enough except within an hour of a DST switch,
  // which never happens inside regular session.
  return guess - etOffsetMs(guess);
}

export function isUsRth(ms) {
  const p = etParts(ms);
  return p.weekday >= 1 && p.weekday <= 5
    && p.minutes >= RTH_OPEN_MIN && p.minutes < RTH_CLOSE_MIN;
}

export function formatTimeNY(ms) {
  const p = etParts(ms);
  const pad = (n) => String(n).padStart(2, '0');
  return `${p.date} ${pad(p.hour)}:${pad(p.minute)}:${pad(p.second)} ${p.tzName}`;
}

/** Raw candle {time(ms),open,high,low,close,volume} -> wire bar (server.js shape). */
export function toBar(c) {
  return {
    time: c.time,
    timeUtc: new Date(c.time).toISOString(),
    timeNY: formatTimeNY(c.time),
    open: c.open,
    high: c.high,
    low: c.low,
    close: c.close,
    volume: c.volume,
  };
}

export function barSig(b) {
  return `${b.open}|${b.high}|${b.low}|${b.close}|${b.volume}`;
}

const INTRADAY_MINUTES = {
  1: 1, 3: 3, 5: 5, 15: 15, 30: 30, 60: 60, 120: 120, 240: 240,
};

export function isDailyResolution(resolution) {
  return resolution === 'D' || resolution === '1D';
}

/**
 * Bucket start (UTC ms) for a bar/candle time under a resolution,
 * or null when the time is outside regular session (intraday/daily).
 * W/M accept any weekday time; the bucket is the week's Monday / month's 1st.
 */
export function bucketStartMs(ms, resolution) {
  const p = etParts(ms);
  if (resolution === 'W') {
    if (p.weekday > 5) return null;
    const monday = new Date(Date.UTC(p.year, p.month - 1, p.day - (p.weekday - 1)));
    return etWallToUtcMs(monday.toISOString().slice(0, 10), 0);
  }
  if (resolution === 'M') {
    if (p.weekday > 5) return null;
    return etWallToUtcMs(`${p.year}-${String(p.month).padStart(2, '0')}-01`, 0);
  }
  if (p.weekday > 5 || p.minutes < RTH_OPEN_MIN || p.minutes >= RTH_CLOSE_MIN) return null;
  if (isDailyResolution(resolution)) return etWallToUtcMs(p.date, 0);
  const step = INTRADAY_MINUTES[resolution];
  if (!step) return null;
  const rel = p.minutes - RTH_OPEN_MIN;
  return etWallToUtcMs(p.date, RTH_OPEN_MIN + Math.floor(rel / step) * step);
}

/** Merge one candle into an aggregate bar (mutates and returns agg). */
export function mergeCandle(agg, c) {
  agg.high = Math.max(agg.high, c.high);
  agg.low = Math.min(agg.low, c.low);
  agg.close = c.close;
  agg.volume += c.volume || 0;
  return agg;
}

export function newAgg(time, c) {
  return {
    time, open: c.open, high: c.high, low: c.low, close: c.close, volume: c.volume || 0,
  };
}

/**
 * Aggregate ascending raw candles into a resolution.
 * Candles outside regular session are dropped (except W/M inputs are
 * expected to be daily bars already). Input must be time-ascending.
 */
export function aggregate(candles, resolution) {
  const out = [];
  let current = null;
  for (const c of candles) {
    const start = bucketStartMs(c.time, resolution);
    if (start === null) continue;
    if (!current || current.time !== start) {
      current = newAgg(start, c);
      out.push(current);
    } else {
      mergeCandle(current, c);
    }
  }
  return out;
}

/** Keep only regular-session candles, ascending, de-duplicated by time. */
export function regularSession(candles) {
  const seen = new Map();
  for (const c of candles) {
    if (isUsRth(c.time)) seen.set(c.time, c);
  }
  return [...seen.values()].sort((a, b) => a.time - b.time);
}

/**
 * Which native Alpaca timeframe to fetch for a resolution, and how the
 * fetched candles become bars:
 *   native:  use as-is (still RTH-filtered)
 *   resample/daily/weekly/monthly: aggregate() from the fetched timeframe
 */
export function historyPlan(resolution) {
  if (['1', '3', '5', '15', '30'].includes(resolution)) {
    return { fetchTf: `${resolution}m`, mode: 'native' };
  }
  if (['60', '120', '240'].includes(resolution)) {
    return { fetchTf: '30m', mode: 'aggregate' };
  }
  // D/1D/W/M all build from regular-session 30m (W/M via daily buckets).
  return { fetchTf: '30m', mode: 'aggregate' };
}

const BARS_PER_DAY = {
  1: 390, 3: 130, 5: 78, 15: 26, 30: 13, 60: 7, 120: 4, 240: 2,
  D: 1, '1D': 1, W: 0.2, M: 0.05,
};

/** Calendar days to fetch so roughly `count` bars exist (weekends/holidays slack). */
export function historyDays(resolution, count, maxDays) {
  const perDay = BARS_PER_DAY[resolution] || 13;
  const tradingDays = Math.ceil(count / perDay);
  const calendar = Math.ceil(tradingDays * 1.6) + 7;
  return Math.min(Math.max(calendar, 7), maxDays);
}
