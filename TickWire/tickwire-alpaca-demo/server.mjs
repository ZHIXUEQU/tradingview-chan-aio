/**
 * TickWire + Alpaca K-line WebSocket bridge (US stocks, RTH only).
 *
 * Drop-in counterpart of tv-api/tv-ws-server/server.js: same wire protocol,
 * so existing clients (realtime_api.rs, test-client) can point at this
 * server instead. Differences are only in the data source:
 *   history: TickWire AlpacaProvider, SIP feed (free plan: ends >=15m ago)
 *   live:    one multiplexed Alpaca IEX WebSocket, 1m bars aggregated
 *            locally into the requested resolution, anchored 09:30 ET.
 * Live volume is IEX-only (a fraction of consolidated volume) and a minute
 * with no IEX trade produces no bar; prices/OHLC shape are usable.
 *
 * 启动: cd TickWire/tickwire-alpaca-demo && npm install && node server.mjs
 * .env 和 logs/ 都相对于本文件所在目录，不依赖启动时的工作目录。
 * APCA_API_KEY_ID / APCA_API_SECRET_KEY 放在本目录 .env（见 env.example.txt），
 * 不要写进仓库。默认端口 4002。
 */
import fs from 'node:fs';
import http from 'node:http';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import {
  SUPPORTED_RESOLUTIONS, aggregate, barSig, bucketStartMs, historyDays,
  historyPlan, isUsRth, mergeCandle, newAgg, regularSession, toBar,
} from './bars.mjs';

const __dirname = path.dirname(fileURLToPath(import.meta.url));

// 内置 .env 解析（与 server.js 无 dotenv 时的行为一致：不覆盖已有环境变量）
{
  const envFile = path.join(__dirname, '.env');
  if (fs.existsSync(envFile)) {
    for (const rawLine of fs.readFileSync(envFile, 'utf8').split(/\r?\n/)) {
      const line = rawLine.trim();
      if (!line || line.startsWith('#')) continue;
      const eq = line.indexOf('=');
      if (eq <= 0) continue;
      const key = line.slice(0, eq).trim();
      if (process.env[key] !== undefined) continue;
      let value = line.slice(eq + 1).trim();
      if (
        (value.startsWith('"') && value.endsWith('"'))
        || (value.startsWith("'") && value.endsWith("'"))
      ) {
        value = value.slice(1, -1);
      }
      process.env[key] = value;
    }
  }
}

// ---------------------------------------------------------------- config
const cfg = {
  port: Number(process.env.PORT || 4002),
  // 默认只监听本机，由 nginx 对外提供服务（与 server.js 一致）
  host: process.env.HOST || '127.0.0.1',
  authToken: process.env.AUTH_TOKEN || '',
  defaultExchange: (process.env.DEFAULT_EXCHANGE || 'NASDAQ').toUpperCase(),
  historyBars: Math.min(Number(process.env.HISTORY_BARS || 1000), 5000),
  maxHistoryDays: Number(process.env.MAX_HISTORY_DAYS || 400),
  maxStreams: Number(process.env.MAX_STREAMS || 20),
  idleCloseMs: Number(process.env.IDLE_CLOSE_MS || 30000),
  flushMs: Number(process.env.FLUSH_MS || 250),
  loadTimeoutMs: Number(process.env.LOAD_TIMEOUT_MS || 20000),
  logLevel: (process.env.LOG_LEVEL || 'info').toLowerCase(),
  logFile: process.env.LOG_FILE || '',
  apiKeyId: process.env.APCA_API_KEY_ID || '',
  apiSecret: process.env.APCA_API_SECRET_KEY || '',
  historyFeed: (process.env.ALPACA_HISTORY_FEED || 'sip').toLowerCase(),
  liveFeed: (process.env.ALPACA_LIVE_FEED || 'iex').toLowerCase(),
  streamUrl: process.env.ALPACA_STREAM_URL || '',
};

if (!cfg.apiKeyId || !cfg.apiSecret) {
  console.error(
    'Missing APCA_API_KEY_ID / APCA_API_SECRET_KEY. '
    + `Put them in ${path.join(__dirname, '.env')} (see env.example.txt) `
    + 'or export them in the environment. Paper keys are enough.',
  );
  process.exit(2);
}
cfg.streamUrl = cfg.streamUrl || `wss://stream.data.alpaca.markets/v2/${cfg.liveFeed}`;

// 依赖在 key 检查之后再加载，缺 key/缺依赖时报错都指向明确的下一步。
let WebSocketServer;
let AlpacaProvider;
try {
  ({ WebSocketServer } = await import('ws'));
  ({ AlpacaProvider } = await import('tickwire'));
} catch (e) {
  console.error(`Cannot load dependencies (${e.message}). Run: npm install`);
  process.exit(2);
}

// ---------------------------------------------------------------- logger
const LEVELS = { debug: 10, info: 20, warn: 30, error: 40 };
let logStream = null;
if (cfg.logFile) {
  const logPath = path.resolve(__dirname, cfg.logFile);
  fs.mkdirSync(path.dirname(logPath), { recursive: true });
  logStream = fs.createWriteStream(logPath, { flags: 'a' });
}

function errStr(e) {
  if (e instanceof Error) return `${e.name}: ${e.message}`;
  if (typeof e === 'string') return e;
  try {
    return JSON.stringify(e);
  } catch (_) {
    return String(e);
  }
}

function log(level, msg, meta) {
  if ((LEVELS[level] || 20) < (LEVELS[cfg.logLevel] || 20)) return;
  const line =
    `${new Date().toISOString()} ${level.toUpperCase().padEnd(5)} ${msg}` +
    (meta ? ` ${JSON.stringify(meta)}` : '');
  (level === 'error' ? console.error : console.log)(line);
  if (logStream) logStream.write(`${line}\n`);
}

// ---------------------------------------------------------------- symbol resolve
// Alpaca 只认裸代码；交易所前缀只用于回显给客户端，与 server.js 的
// 内置兜底表保持一致，让 symbol 字段长得一样。
const BUILTIN_EXCHANGE = {
  SPY: 'AMEX', IWM: 'AMEX', DIA: 'AMEX', GLD: 'AMEX', SLV: 'AMEX', XLF: 'AMEX', XLE: 'AMEX',
  XLK: 'AMEX', XLV: 'AMEX', XLY: 'AMEX', XLP: 'AMEX', XLI: 'AMEX', XLU: 'AMEX', XLB: 'AMEX',
  SOXL: 'AMEX', SOXS: 'AMEX', TQQQ: 'NASDAQ', SQQQ: 'NASDAQ', QQQ: 'NASDAQ', SMH: 'NASDAQ',
  YINN: 'AMEX', YANG: 'AMEX', FXI: 'AMEX', KWEB: 'AMEX', TLT: 'NASDAQ', UVXY: 'AMEX',
  SPXL: 'AMEX', SPXS: 'AMEX', TNA: 'AMEX', TZA: 'AMEX', LABU: 'AMEX', LABD: 'AMEX',
  BA: 'NYSE', JPM: 'NYSE', BABA: 'NYSE', TSM: 'NYSE', AAPL: 'NASDAQ', NVDA: 'NASDAQ', TSLA: 'NASDAQ',
};
for (const pair of String(process.env.SYMBOL_EXCHANGE_MAP || '').split(',')) {
  const [t, ex] = pair.split(':').map((x) => (x || '').trim().toUpperCase());
  if (t && ex) BUILTIN_EXCHANGE[t] = ex;
}

/** 带 ":" 的完整写法原样回显；只有代码时用内置表/默认交易所拼前缀 */
function parseSymbol(input) {
  const s = String(input || '').trim().toUpperCase();
  if (!/^[A-Z0-9._-]+(:[A-Z0-9._-]+)?$/.test(s)) return null;
  if (s.includes(':')) return { full: s, ticker: s.split(':')[1] };
  const exchange = BUILTIN_EXCHANGE[s] || cfg.defaultExchange;
  return { full: `${exchange}:${s}`, ticker: s };
}

/** 经过 nginx 时取真实客户端 IP */
function clientIp(req) {
  const xff = req.headers['x-forwarded-for'];
  if (xff) return String(xff).split(',')[0].trim();
  return req.socket.remoteAddress;
}

// ---------------------------------------------------------------- helpers
const stats = { msgSent: 0, barsSent: 0, historySent: 0, reconnects: 0 };

function send(ws, obj) {
  if (ws.readyState !== 1) return;
  ws.send(JSON.stringify(obj));
  stats.msgSent += 1;
}

// ---------------------------------------------------------------- Alpaca live feed
/**
 * One multiplexed Alpaca WebSocket for all tickers (free plan allows a
 * single connection; TickWire streamCandles would open one per symbol).
 * Emits 1m bars to registered streams; reconnects with backoff and then
 * asks every stream to reload history, mirroring server.js behaviour.
 */
class AlpacaFeed {
  constructor(onMinuteBar, onReconnect) {
    this.onMinuteBar = onMinuteBar;
    this.onReconnect = onReconnect;
    this.tickers = new Map(); // ticker -> refcount
    this.ws = null;
    this.authed = false;
    this.closed = false;
    this.retryDelay = 1000;
    this.retryTimer = null;
    this.everConnected = false;
  }

  connect() {
    if (this.closed || this.ws) return;
    log('info', 'alpaca stream connecting', { url: cfg.streamUrl });
    const ws = new WebSocket(cfg.streamUrl);
    this.ws = ws;
    this.authed = false;

    ws.addEventListener('open', () => {
      if (this.ws !== ws) return;
      log('info', 'alpaca websocket connected');
    });
    ws.addEventListener('message', (event) => {
      if (this.ws !== ws) return;
      let msgs;
      try {
        msgs = JSON.parse(event.data);
      } catch (_) {
        return;
      }
      for (const msg of Array.isArray(msgs) ? msgs : [msgs]) this.onMessage(msg);
    });
    ws.addEventListener('close', (e) => {
      if (this.ws !== ws) return;
      log('warn', 'alpaca websocket disconnected', { code: e.code, reason: e.reason || '' });
      this.ws = null;
      this.authed = false;
      this.scheduleRetry();
    });
    ws.addEventListener('error', (e) => {
      if (this.ws !== ws) return;
      log('error', 'alpaca websocket error', { err: errStr(e.message || e) });
    });
  }

  onMessage(msg) {
    if (msg.T === 'success' && msg.msg === 'connected') {
      this.ws.send(JSON.stringify({
        action: 'auth', key: cfg.apiKeyId, secret: cfg.apiSecret,
      }));
    } else if (msg.T === 'success' && msg.msg === 'authenticated') {
      this.authed = true;
      this.retryDelay = 1000;
      const tickers = [...this.tickers.keys()];
      log('info', 'alpaca authenticated', { tickers });
      if (tickers.length) {
        this.ws.send(JSON.stringify({ action: 'subscribe', bars: tickers }));
      }
      if (this.everConnected) this.onReconnect();
      this.everConnected = true;
    } else if (msg.T === 'subscription') {
      log('info', 'alpaca subscription confirmed', { bars: msg.bars || [] });
    } else if (msg.T === 'b') {
      this.onMinuteBar(msg);
    } else if (msg.T === 'error') {
      log('error', 'alpaca stream error', { code: msg.code, msg: msg.msg });
      // Auth failures leave the socket open but useless; close to reconnect.
      if (msg.code === 402 || msg.code === 403) {
        try { this.ws.close(); } catch (_) { /* ignore */ }
      }
    }
  }

  scheduleRetry() {
    if (this.closed || this.retryTimer) return;
    const delay = this.retryDelay;
    this.retryDelay = Math.min(this.retryDelay * 2, 30000);
    stats.reconnects += 1;
    log('warn', 'alpaca stream reconnect scheduled', { delayMs: delay });
    this.retryTimer = setTimeout(() => {
      this.retryTimer = null;
      this.connect();
    }, delay);
  }

  addTicker(ticker) {
    const n = (this.tickers.get(ticker) || 0) + 1;
    this.tickers.set(ticker, n);
    this.connect();
    if (n === 1 && this.authed && this.ws) {
      this.ws.send(JSON.stringify({ action: 'subscribe', bars: [ticker] }));
    }
  }

  removeTicker(ticker) {
    const n = (this.tickers.get(ticker) || 0) - 1;
    if (n > 0) {
      this.tickers.set(ticker, n);
      return;
    }
    this.tickers.delete(ticker);
    if (this.authed && this.ws) {
      this.ws.send(JSON.stringify({ action: 'unsubscribe', bars: [ticker] }));
    }
  }

  destroy() {
    this.closed = true;
    clearTimeout(this.retryTimer);
    try {
      if (this.ws) this.ws.close();
    } catch (_) { /* ignore */ }
    this.ws = null;
  }
}

// ---------------------------------------------------------------- Stream
const provider = new AlpacaProvider({ feed: cfg.historyFeed, adjustment: 'raw' });

/** 一个 (交易所:代码, 周期) 一条流，多个前端共享；历史走 SIP，实时本地聚合 */
class Stream {
  constructor(sym, resolution, onEmpty) {
    this.full = sym.full;
    this.ticker = sym.ticker;
    this.resolution = resolution;
    this.key = `${this.full}|${resolution}`;
    this.onEmpty = onEmpty;
    this.subs = new Map(); // ws -> count
    this.ready = false;
    this.closed = false;
    this.history = []; // raw candles, ascending, RTH only
    this.current = null; // forming aggregate bar (raw candle shape)
    this.dirty = false;
    this.sent = new Map(); // barTime -> signature
    this.idleTimer = null;
    this.loadTimer = null;
    this.loadRetryTimer = null;
    this.loadGen = 0;
    this.lastUpdateAt = 0;
    this.flushTimer = setInterval(() => this.flush(), cfg.flushMs);
    feed.addTicker(this.ticker);
    this.loadHistory();
  }

  scheduleLoadRetry() {
    if (this.closed || this.loadRetryTimer) return;
    this.loadRetryTimer = setTimeout(() => {
      this.loadRetryTimer = null;
      if (!this.closed && this.subs.size > 0) this.loadHistory();
    }, 30000);
  }

  async loadHistory() {
    log('info', 'stream connecting', { key: this.key });
    this.ready = false;
    const gen = ++this.loadGen;
    clearTimeout(this.loadTimer);
    this.loadTimer = setTimeout(() => {
      if (this.ready || this.closed) return;
      log('warn', 'load timeout', { key: this.key });
      this.broadcast({
        type: 'error',
        code: 'load_timeout',
        symbol: this.full,
        message: 'No data from Alpaca, retrying',
      });
      this.scheduleLoadRetry();
    }, cfg.loadTimeoutMs);

    const plan = historyPlan(this.resolution);
    const days = historyDays(this.resolution, cfg.historyBars, cfg.maxHistoryDays);
    // Free-plan SIP history must end at least 15 minutes ago.
    const to = new Date(Date.now() - 16 * 60_000).toISOString();
    const from = new Date(Date.now() - days * 86_400_000).toISOString();
    try {
      const candles = await provider.getCandles(this.ticker, plan.fetchTf, { from, to });
      if (this.closed || gen !== this.loadGen) return;
      const rth = regularSession(candles);
      this.history = plan.mode === 'native' ? rth : aggregate(rth, this.resolution);
      this.ready = true;
      clearTimeout(this.loadTimer);
      this.lastUpdateAt = Date.now();
      const recent = this.currentBars(50);
      this.sent.clear();
      recent.forEach((b) => this.sent.set(b.time, barSig(b)));
      log('info', 'history ready', {
        key: this.key,
        totalPeriods: this.history.length,
        latest: recent.length ? recent[recent.length - 1].timeNY : null,
      });
      for (const [ws, count] of this.subs) this.sendHistory(ws, count);
      // A live bucket may already be forming ahead of the delayed history.
      if (this.current) this.dirty = true;
    } catch (e) {
      if (this.closed || gen !== this.loadGen) return;
      clearTimeout(this.loadTimer);
      log('error', 'history load failed', { key: this.key, err: errStr(e) });
      this.broadcast({
        type: 'error', code: 'chart_error', symbol: this.full, message: errStr(e),
      });
      this.scheduleLoadRetry();
    }
  }

  /**
   * Forming live bar merged with the same-bucket history bar, if any.
   * History ends >=15m ago (free SIP) and live minutes start at subscribe
   * time, so the two halves of a bucket normally do not overlap.
   */
  effectiveCurrent() {
    if (!this.current) return null;
    const last = this.history[this.history.length - 1];
    if (!last || last.time !== this.current.time) return this.current;
    return mergeCandle({ ...last }, this.current);
  }

  /** History merged with the forming live bar, latest `count`, ascending. */
  currentBars(count) {
    let list = this.history;
    const current = this.effectiveCurrent();
    if (current) {
      const last = list[list.length - 1];
      if (!last || current.time > last.time) {
        list = [...list, current];
      } else if (current.time === last.time) {
        list = [...list.slice(0, -1), current];
      }
    }
    if (count && list.length > count) list = list.slice(-count);
    return list.map(toBar);
  }

  sendHistory(ws, count) {
    if (ws.readyState !== 1) return; // 忽略 /bars 使用的占位订阅
    const list = this.currentBars(count);
    send(ws, {
      type: 'history',
      symbol: this.full,
      resolution: this.resolution,
      count: list.length,
      bars: list,
      serverTime: Date.now(),
    });
    stats.historySent += 1;
    log('info', 'history sent', {
      key: this.key,
      bars: list.length,
      first: list[0] && list[0].timeNY,
      last: list.length ? list[list.length - 1].timeNY : null,
    });
  }

  /** One live IEX 1m bar for this stream's ticker. */
  onMinuteBar(bar) {
    const time = Date.parse(bar.t);
    if (!Number.isFinite(time) || !isUsRth(time)) {
      log('debug', 'bar ignored: outside RTH', { key: this.key, t: bar.t });
      return;
    }
    const start = bucketStartMs(time, this.resolution);
    if (start === null) return;
    const minute = {
      time, open: bar.o, high: bar.h, low: bar.l, close: bar.c, volume: bar.v || 0,
    };
    if (!this.current || start > this.current.time) {
      // Bucket rolled: finalize the previous forming bar before starting anew.
      if (this.current && this.ready) this.pushBar(this.effectiveCurrent());
      this.current = newAgg(start, minute);
    } else if (start === this.current.time) {
      mergeCandle(this.current, minute);
    } else {
      return; // stale minute for an older bucket
    }
    this.lastUpdateAt = Date.now();
    this.dirty = true;
  }

  pushBar(raw) {
    const b = toBar(raw);
    const sig = barSig(b);
    if (this.sent.get(b.time) === sig) return;
    this.sent.set(b.time, sig);
    stats.barsSent += 1;
    log('debug', 'bar update', {
      key: this.key,
      receivedAt: new Date().toISOString(),
      barUtc: b.timeUtc,
      barNY: b.timeNY,
      close: b.close,
      volume: b.volume,
    });
    this.broadcast({
      type: 'bar',
      symbol: this.full,
      resolution: this.resolution,
      bar: b,
      serverTime: Date.now(),
    });
  }

  /** 每 FLUSH_MS 最多推一次形成中的 bar（与 server.js 的 flush 语义一致） */
  flush() {
    if (!this.ready || !this.dirty || !this.current || this.subs.size === 0) return;
    this.dirty = false;
    this.pushBar(this.effectiveCurrent());
  }

  broadcast(obj) {
    for (const ws of this.subs.keys()) send(ws, obj);
  }

  subscribe(ws, count) {
    clearTimeout(this.idleTimer);
    this.idleTimer = null;
    this.subs.set(ws, count);
    if (this.ready) this.sendHistory(ws, count);
  }

  unsubscribe(ws) {
    this.subs.delete(ws);
    if (this.subs.size === 0 && !this.idleTimer) {
      this.idleTimer = setTimeout(() => {
        if (this.subs.size === 0) {
          log('info', 'stream idle, closing', { key: this.key });
          this.onEmpty(this);
        }
      }, cfg.idleCloseMs);
    }
  }

  destroy() {
    this.closed = true;
    clearInterval(this.flushTimer);
    clearTimeout(this.idleTimer);
    clearTimeout(this.loadTimer);
    clearTimeout(this.loadRetryTimer);
    feed.removeTicker(this.ticker);
    this.subs.clear();
  }
}

// ---------------------------------------------------------------- StreamManager
const streams = new Map();

const feed = new AlpacaFeed(
  (bar) => {
    for (const s of streams.values()) {
      if (s.ticker === bar.S) s.onMinuteBar(bar);
    }
  },
  () => {
    // Alpaca reconnected: reload history so gaps get filled, like server.js.
    for (const s of streams.values()) {
      s.broadcast({ type: 'status', status: 'reconnecting', symbol: s.full });
      s.loadHistory();
    }
  },
);

function getStream(sym, resolution) {
  const key = `${sym.full}|${resolution}`;
  let s = streams.get(key);
  if (s) return s;
  if (streams.size >= cfg.maxStreams) return null;
  s = new Stream(sym, resolution, (st) => {
    st.destroy();
    streams.delete(st.key);
  });
  streams.set(key, s);
  return s;
}

function waitReady(stream, timeoutMs) {
  return new Promise((resolve) => {
    const t0 = Date.now();
    const timer = setInterval(() => {
      if (stream.ready) {
        clearInterval(timer);
        resolve(true);
      } else if (Date.now() - t0 > timeoutMs) {
        clearInterval(timer);
        resolve(false);
      }
    }, 100);
  });
}

// ---------------------------------------------------------------- HTTP
function authOk(req, url) {
  if (!cfg.authToken) return true;
  return url.searchParams.get('token') === cfg.authToken || req.headers['x-auth-token'] === cfg.authToken;
}

function json(res, code, obj) {
  res.writeHead(code, { 'Content-Type': 'application/json; charset=utf-8' });
  res.end(JSON.stringify(obj));
}

const server = http.createServer(async (req, res) => {
  const url = new URL(req.url, 'http://localhost');
  try {
    if (url.pathname === '/health') {
      return json(res, 200, {
        status: 'ok',
        uptimeSec: Math.round(process.uptime()),
        clients: wss.clients.size,
        stats,
        streams: [...streams.values()].map((s) => ({
          key: s.key,
          ready: s.ready,
          subscribers: s.subs.size,
          lastUpdateAgoSec: s.lastUpdateAt ? Math.round((Date.now() - s.lastUpdateAt) / 1000) : null,
        })),
      });
    }

    // 调试用：curl "http://127.0.0.1:4002/bars?symbol=QQQ&resolution=3&count=20"
    if (url.pathname === '/bars') {
      if (!authOk(req, url)) return json(res, 401, { error: 'unauthorized' });
      const sym = parseSymbol(url.searchParams.get('symbol'));
      const resolution = url.searchParams.get('resolution') || '3';
      const count = Math.min(Number(url.searchParams.get('count') || 100), cfg.historyBars);
      if (!sym) return json(res, 400, { error: 'invalid symbol' });
      if (!SUPPORTED_RESOLUTIONS.has(resolution)) return json(res, 400, { error: 'unsupported resolution' });
      const stream = getStream(sym, resolution);
      if (!stream) return json(res, 503, { error: 'too many streams' });
      const placeholder = {}; // 占位订阅，防止流在等待期间被空闲关闭
      stream.subs.set(placeholder, count);
      clearTimeout(stream.idleTimer);
      stream.idleTimer = null;
      const ok = await waitReady(stream, cfg.loadTimeoutMs);
      const bars = ok ? stream.currentBars(count) : [];
      stream.unsubscribe(placeholder);
      if (!ok) return json(res, 504, { error: 'timeout waiting for Alpaca' });
      log('info', 'http /bars', { symbol: sym.full, count: bars.length });
      return json(res, 200, { symbol: sym.full, resolution, count: bars.length, bars });
    }

    return json(res, 404, { error: 'not found' });
  } catch (e) {
    log('error', 'http handler failed', { err: errStr(e) });
    return json(res, 500, { error: 'internal error' });
  }
});

// ---------------------------------------------------------------- WebSocket
const wss = new WebSocketServer({ server, path: '/ws' });

wss.on('connection', (ws, req) => {
  const url = new URL(req.url, 'http://localhost');
  const ip = clientIp(req);

  if (!authOk(req, url)) {
    log('warn', 'ws rejected: bad token', { ip });
    ws.close(4401, 'unauthorized');
    return;
  }

  ws.isAlive = true;
  ws.mySubs = new Set(); // stream keys
  log('info', 'ws client connected', { ip, clients: wss.clients.size });

  ws.on('pong', () => {
    ws.isAlive = true;
  });

  ws.on('message', (raw) => {
    let msg;
    try {
      msg = JSON.parse(raw.toString());
    } catch (_) {
      return send(ws, { type: 'error', code: 'bad_json', message: 'Invalid JSON' });
    }

    if (msg.action === 'ping') return send(ws, { type: 'pong', serverTime: Date.now() });

    if (msg.action === 'subscribe' || msg.action === 'unsubscribe') {
      const sym = parseSymbol(msg.symbol);
      const resolution = String(msg.resolution || '3');
      if (!sym) return send(ws, { type: 'error', code: 'bad_symbol', message: `Invalid symbol: ${msg.symbol}` });
      if (!SUPPORTED_RESOLUTIONS.has(resolution)) {
        return send(ws, {
          type: 'error',
          code: 'bad_resolution',
          message: `Unsupported resolution ${resolution}. Supported: ${[...SUPPORTED_RESOLUTIONS].join(',')}`,
        });
      }
      const key = `${sym.full}|${resolution}`;

      if (msg.action === 'unsubscribe') {
        const s = streams.get(key);
        if (s) s.unsubscribe(ws);
        ws.mySubs.delete(key);
        log('info', 'unsubscribe', { ip, key });
        return send(ws, { type: 'unsubscribed', symbol: sym.full, resolution });
      }

      const count = Math.min(Math.max(Number(msg.count) || 500, 1), cfg.historyBars);
      const stream = getStream(sym, resolution);
      if (!stream) {
        return send(ws, { type: 'error', code: 'too_many_streams', message: 'Server stream limit reached' });
      }
      ws.mySubs.add(key);
      log('info', 'subscribe', { ip, key, count });
      send(ws, { type: 'subscribed', symbol: sym.full, resolution, count });
      stream.subscribe(ws, count);
      return undefined;
    }

    return send(ws, { type: 'error', code: 'bad_action', message: `Unknown action: ${msg.action}` });
  });

  ws.on('close', () => {
    for (const key of ws.mySubs) {
      const s = streams.get(key);
      if (s) s.unsubscribe(ws);
    }
    log('info', 'ws client closed', { ip, clients: wss.clients.size });
  });

  ws.on('error', (e) => log('warn', 'ws client error', { ip, err: errStr(e) }));
});

// 客户端心跳：30 秒 ping，没回应就断开
setInterval(() => {
  for (const ws of wss.clients) {
    if (!ws.isAlive) {
      log('warn', 'ws client heartbeat timeout, terminating');
      ws.terminate();
      continue;
    }
    ws.isAlive = false;
    ws.ping();
  }
}, 30000);

// 每分钟一条状态日志
setInterval(() => {
  log('info', 'stats', {
    clients: wss.clients.size,
    streams: [...streams.values()].map((s) => ({
      key: s.key,
      ready: s.ready,
      subs: s.subs.size,
      lastUpdateAgoSec: s.lastUpdateAt ? Math.round((Date.now() - s.lastUpdateAt) / 1000) : null,
    })),
    ...stats,
  });
}, 60000);

// ---------------------------------------------------------------- lifecycle
server.listen(cfg.port, cfg.host, () => {
  log('info', 'server listening', {
    url: `ws://${cfg.host}:${cfg.port}/ws`,
    defaultExchange: cfg.defaultExchange,
    historyBars: cfg.historyBars,
    auth: cfg.authToken ? 'enabled' : 'disabled',
    historyFeed: cfg.historyFeed,
    liveFeed: cfg.liveFeed,
    node: process.version,
    envFile: path.join(__dirname, '.env'),
  });
});

function shutdown(sig) {
  log('info', `received ${sig}, shutting down`);
  for (const s of streams.values()) s.destroy();
  feed.destroy();
  wss.close();
  server.close(() => process.exit(0));
  setTimeout(() => process.exit(0), 3000).unref();
}
process.on('SIGINT', () => shutdown('SIGINT'));
process.on('SIGTERM', () => shutdown('SIGTERM'));
process.on('unhandledRejection', (e) => log('error', 'unhandledRejection', { err: errStr(e) }));
process.on('uncaughtException', (e) => log('error', 'uncaughtException', { err: errStr(e) }));
