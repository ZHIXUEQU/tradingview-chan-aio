/**
 * Offline self-test for bars.mjs (no network, no keys): node selftest.mjs
 * Covers ET anchoring across DST, RTH filtering, resample/daily/weekly
 * aggregation and the wire bar shape.
 */
import assert from 'node:assert';
import {
  aggregate, bucketStartMs, etParts, etWallToUtcMs, historyDays,
  historyPlan, isUsRth, regularSession, toBar,
} from './bars.mjs';

let passed = 0;
function check(name, fn) {
  fn();
  passed += 1;
  console.log('ok -', name);
}

// 2026-12-29 is a Tuesday, EST (UTC-5): 09:30 ET = 14:30 UTC.
const decOpen = etWallToUtcMs('2026-12-29', 570);
check('ET wall to UTC (EST)', () => {
  assert.equal(new Date(decOpen).toISOString(), '2026-12-29T14:30:00.000Z');
  assert.equal(etParts(decOpen).minutes, 570);
  assert.equal(etParts(decOpen).weekday, 2);
});

// 2026-07-01 is a Wednesday, EDT (UTC-4): 09:30 ET = 13:30 UTC.
check('ET wall to UTC (EDT)', () => {
  assert.equal(
    new Date(etWallToUtcMs('2026-07-01', 570)).toISOString(),
    '2026-07-01T13:30:00.000Z',
  );
});

check('RTH filter', () => {
  assert.equal(isUsRth(decOpen), true);
  assert.equal(isUsRth(decOpen - 60_000), false); // 09:29 ET
  assert.equal(isUsRth(etWallToUtcMs('2026-12-29', 960)), false); // 16:00 ET
  assert.equal(isUsRth(etWallToUtcMs('2026-12-26', 600)), false); // Saturday
});

check('intraday buckets anchor at 09:30 ET', () => {
  const t1137 = etWallToUtcMs('2026-12-29', 11 * 60 + 37);
  assert.equal(etParts(bucketStartMs(t1137, '3')).minutes, 11 * 60 + 36);
  assert.equal(etParts(bucketStartMs(t1137, '60')).minutes, 11 * 60 + 30);
  assert.equal(etParts(bucketStartMs(t1137, '120')).minutes, 11 * 60 + 30);
  assert.equal(etParts(bucketStartMs(t1137, '240')).minutes, 9 * 60 + 30);
  const t1530 = etWallToUtcMs('2026-12-29', 15 * 60 + 45);
  assert.equal(etParts(bucketStartMs(t1530, '240')).minutes, 13 * 60 + 30);
});

check('daily/weekly/monthly bucket times are ET midnight', () => {
  const tue = etWallToUtcMs('2026-12-29', 600);
  assert.equal(etParts(bucketStartMs(tue, '1D')).minutes, 0);
  assert.equal(etParts(bucketStartMs(tue, 'D')).date, '2026-12-29');
  assert.equal(etParts(bucketStartMs(tue, 'W')).date, '2026-12-28'); // Monday
  assert.equal(etParts(bucketStartMs(tue, 'M')).date, '2026-12-01');
});

// One regular session of synthetic 30m candles, plus pre/post noise.
function session30m(date, base) {
  const out = [{ time: etWallToUtcMs(date, 540), open: 1, high: 1, low: 1, close: 1, volume: 1 }];
  for (let i = 0; i < 13; i += 1) {
    out.push({
      time: etWallToUtcMs(date, 570 + i * 30),
      open: base + i, high: base + i + 2, low: base + i - 1,
      close: base + i + 1, volume: 100,
    });
  }
  out.push({ time: etWallToUtcMs(date, 990), open: 1, high: 1, low: 1, close: 1, volume: 1 });
  return out;
}

check('regularSession drops pre/post market', () => {
  assert.equal(regularSession(session30m('2026-12-29', 100)).length, 13);
});

check('60/120/240 resample from 30m', () => {
  const rth = regularSession(session30m('2026-12-29', 100));
  assert.equal(aggregate(rth, '60').length, 7); // last bucket is 30m stub
  assert.equal(aggregate(rth, '120').length, 4);
  const h4 = aggregate(rth, '240');
  assert.equal(h4.length, 2);
  assert.equal(h4[0].open, 100);
  assert.equal(h4[0].close, 108); // 8th 30m candle close
  assert.equal(h4[0].volume, 800);
  assert.equal(etParts(h4[1].time).minutes, 13 * 60 + 30);
});

check('daily aggregates regular session only', () => {
  const rth = regularSession(session30m('2026-12-29', 100));
  const daily = aggregate(rth, '1D');
  assert.equal(daily.length, 1);
  assert.equal(daily[0].open, 100);
  assert.equal(daily[0].close, 113);
  assert.equal(daily[0].volume, 1300);
  assert.equal(etParts(daily[0].time).minutes, 0);
});

check('weekly aggregates across days', () => {
  const candles = [
    ...regularSession(session30m('2026-12-28', 100)), // Monday
    ...regularSession(session30m('2026-12-29', 200)), // Tuesday
  ];
  const weekly = aggregate(candles, 'W');
  assert.equal(weekly.length, 1);
  assert.equal(weekly[0].open, 100);
  assert.equal(weekly[0].close, 213);
  assert.equal(etParts(weekly[0].time).date, '2026-12-28');
});

check('wire bar shape matches server.js', () => {
  const b = toBar({ time: decOpen, open: 1, high: 2, low: 0.5, close: 1.5, volume: 10 });
  assert.deepEqual(
    Object.keys(b).sort(),
    ['close', 'high', 'low', 'open', 'time', 'timeNY', 'timeUtc', 'volume'],
  );
  assert.equal(b.timeUtc, '2026-12-29T14:30:00.000Z');
  assert.match(b.timeNY, /^2026-12-29 09:30:00 /);
});

check('history plan and range', () => {
  assert.deepEqual(historyPlan('3'), { fetchTf: '3m', mode: 'native' });
  assert.deepEqual(historyPlan('120'), { fetchTf: '30m', mode: 'aggregate' });
  assert.deepEqual(historyPlan('1D'), { fetchTf: '30m', mode: 'aggregate' });
  assert.ok(historyDays('3', 1000, 400) >= 14);
  assert.equal(historyDays('1D', 5000, 400), 400); // capped
});

console.log(`\n${passed} checks passed`);
