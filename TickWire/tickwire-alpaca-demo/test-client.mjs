/**
 * 用法:
 *   node test-client.mjs [symbol] [resolution] [count] [url]
 *   node test-client.mjs QQQ 3 20 ws://127.0.0.1:4002/ws
 * 带 token: url 里加 ?token=<AUTH_TOKEN>
 * 与 tv-api/tv-ws-server/test-client.cjs 打印格式一致；用 Node 内置
 * WebSocket（Node >= 22），不需要 ws 依赖。
 */
const symbol = process.argv[2] || 'QQQ';
const resolution = process.argv[3] || '3';
const count = Number(process.argv[4] || 20);
const url = process.argv[5] || 'ws://127.0.0.1:4002/ws';

const ws = new WebSocket(url);

ws.addEventListener('open', () => {
  console.log(new Date().toISOString(), 'connected', url);
  ws.send(JSON.stringify({ action: 'subscribe', symbol, resolution, count }));
});

ws.addEventListener('message', (event) => {
  const now = new Date().toISOString();
  const m = JSON.parse(event.data);

  if (m.type === 'history') {
    const first = m.bars[0];
    const last = m.bars[m.bars.length - 1];
    console.log(now, `HISTORY ${m.symbol} ${m.resolution} bars=${m.count}`);
    if (first) console.log('   first:', first.timeNY, '| UTC', first.timeUtc);
    if (last) console.log('   last :', last.timeNY, '| UTC', last.timeUtc, 'close', last.close, 'vol', last.volume);
    return;
  }
  if (m.type === 'bar') {
    const b = m.bar;
    console.log(now, `BAR  NY ${b.timeNY}  O${b.open} H${b.high} L${b.low} C${b.close} V${b.volume}`);
    return;
  }
  console.log(now, m.type.toUpperCase(), JSON.stringify(m));
});

ws.addEventListener('close', (e) => console.log(new Date().toISOString(), 'closed', e.code, e.reason || ''));
ws.addEventListener('error', (e) => console.error('error', e.message || e));

setInterval(() => ws.readyState === 1 && ws.send(JSON.stringify({ action: 'ping' })), 20000);
