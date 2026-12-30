//! 近似实时缠论 WebSocket 服务（TwelveData tick 或 TradingView 3m bar 驱动）。
//!
//! 数据流：
//!   TwelveData WS `/quotes/price`（tick price）
//!     -> 本地按 3 分钟窗口聚合成 OHLC（bar 标签 = 窗口开始时间，RTH 09:30–16:00 ET）
//!     -> 窗口收盘后 `ChanEngine::push_bar`
//!     -> 把笔 / 中枢 / 买卖点快照推给浏览器
//!
//! 数据来源（按时间顺序拼接后喂给引擎）：
//!   ① DB `kline` 表的离线 3m 历史（次日北京时间 8 点后才更新，盘中没有当天数据）；
//!   ② TwelveData REST 1min -> 本地重采样 3m：
//!        - 暖机时补当天已走完的 bar，并用当前未收盘窗口已有的 1m 初始化 `FormingWindow`；
//!        - WS 重连 / 运行中发现缺口时再补（`SymbolState::apply_backfill`）；
//!   ③ TwelveData WS tick -> 本地聚合 3m，或可选 TradingView WS 直接提供 3m bar。
//!
//! 引擎只能追加（push_bar），所以 bar 推入前必须保证前面没有缺口：
//! 发现缺口时，已收盘的窗口先放进 `held`，REST 补洞完成后再按序释放。
//!
//! 该服务与 `/api/chan/analyze` 共用同一份 `ChanConfig`（`chan_core::analyze_config`），
//! 因此同一批 K 线在离线和实时两条路径下的笔 / 中枢 / 买卖点完全一致。
//!
//! 实时服务支持串行订阅多个 symbol，以适配 TwelveData basic plan 限制（同时最多 1 个）：
//!   1. 连接建立后，先订阅第一个 desired symbol；
//!   2. 等到 `subscribe-status` success 后，再订阅队列中的下一个；
//!   3. 取消当前订阅后，如果队列非空，立即发下一个。

use anyhow::Context;
use axum::{
    extract::{
        Query, State,
        ws::{Message, WebSocket, WebSocketUpgrade},
    },
    response::IntoResponse,
    routing::get,
    Router,
};
use chan_core::{
    analyze_config,
    common::CFreq,
    domain::Element,
    BarData, ChanEngine,
};
use chrono::{DateTime, Datelike, LocalResult, NaiveDate, NaiveDateTime, TimeZone, Timelike, Utc, Weekday};
use chrono_tz::America::New_York;
use futures_util::{SinkExt, StreamExt};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::{
    collections::{BTreeMap, BTreeSet, HashMap},
    env,
    net::SocketAddr,
    sync::{
        atomic::{AtomicBool, AtomicU64, Ordering},
        Arc,
    },
    time::Duration,
};
use tokio::{
    net::{TcpListener, TcpStream},
    sync::mpsc,
    time::MissedTickBehavior,
};
use tokio_postgres::{types::Type, Client, NoTls};
use tokio_tungstenite::{
    client_async_tls_with_config, connect_async, tungstenite::Message as ClientMessage, Connector,
};
use tokio_tungstenite::WebSocketStream;

// ---------------------------------------------------------------------------
// 常量
// ---------------------------------------------------------------------------

/// 3 分钟窗口，单位毫秒。
const BAR_MS: i64 = 180_000;
/// 美股常规交易时段 09:30（含）– 16:00（不含），美东分钟数。
const RTH_OPEN_MINUTE: i64 = 9 * 60 + 30;
const RTH_CLOSE_MINUTE: i64 = 16 * 60;
/// 窗口收盘后额外等待的宽限时间：TwelveData tick 本身有几十秒延迟，
/// 留出足够时间让最后一批 tick 到达后再确认 bar。
const CLOSE_GRACE_MS: i64 = 90_000;
/// 补洞最多尝试次数（REST 1m 有延迟，缺口窗口可能暂时还拿不到）；用完后强制放行，宁可有洞也不卡死。
const MAX_BACKFILL_ATTEMPTS: u32 = 4;
/// 两次补洞重试的间隔。
const BACKFILL_RETRY_MS: i64 = 20_000;
/// TwelveData 官方 WS 地址。
const TWELVEDATA_WS: &str = "wss://ws.twelvedata.com/v1/quotes/price";
/// TwelveData REST 基地址。
const TWELVEDATA_REST: &str = "https://api.twelvedata.com";
/// Self-hosted TradingView bridge WebSocket endpoint.
const TV_WS_DEFAULT: &str = "wss://tvws.kq2022.eu.org/tv/ws";

static NEXT_SUBSCRIBER_ID: AtomicU64 = AtomicU64::new(1);

    /// 详细调试日志开关（逐 tick/bar、原始行情消息、心跳等）。
/// 默认关闭；启动时设置环境变量 `REALTIME_DEBUG=1`（或 true / yes / on）打开。
static DEBUG_LOG: AtomicBool = AtomicBool::new(false);

/// 仅在 `REALTIME_DEBUG` 打开时输出；参数在关闭时不会被求值。
macro_rules! debug_log {
    ($($arg:tt)*) => {
        if DEBUG_LOG.load(Ordering::Relaxed) {
            eprintln!($($arg)*);
        }
    };
}

// ---------------------------------------------------------------------------
// 对外协议
// ---------------------------------------------------------------------------

#[derive(Clone)]
struct AppState {
    cmd_tx: mpsc::UnboundedSender<Cmd>,
}

#[derive(Deserialize)]
struct SubscribeQuery {
    symbol: String,
    #[serde(default = "default_resolution")]
    resolution: String,
}

fn default_resolution() -> String {
    "3".to_string()
}

fn resolution_config(resolution: &str) -> Option<(&'static str, i64)> {
    match resolution.trim().to_ascii_lowercase().as_str() {
        "1" | "1m" | "1min" | "1minute" => Some(("1m", 60_000)),
        "3" | "3m" | "3min" | "3minutes" => Some(("3m", 180_000)),
        "5" | "5m" | "5min" | "5minutes" => Some(("5m", 300_000)),
        "15" | "15m" | "15min" | "15minutes" => Some(("15m", 900_000)),
        "30" | "30m" | "30min" | "30minutes" => Some(("30m", 1_800_000)),
        "60" | "1h" | "1hour" => Some(("1h", 3_600_000)),
        "120" | "2h" | "2hour" => Some(("2h", 7_200_000)),
        "240" | "4h" | "4hour" => Some(("4h", 14_400_000)),
        "1d" | "d" | "1day" => Some(("1d", 86_400_000)),
        _ => None,
    }
}

fn canonical_resolution(resolution: &str) -> Option<&'static str> {
    match resolution_config(resolution)?.0 {
        "1m" => Some("1"), "3m" => Some("3"), "5m" => Some("5"),
        "15m" => Some("15"), "30m" => Some("30"), "1h" => Some("60"),
        "2h" => Some("120"), "4h" => Some("240"), "1d" => Some("1D"), _ => None,
    }
}

fn analyze_level(resolution: &str) -> Option<&'static str> {
    match resolution_config(resolution)?.0 {
        "1m" => Some("1m"),
        "3m" => Some("3m"),
        "5m" => Some("5m"),
        "15m" => Some("15m"),
        "30m" => Some("30m"),
        "1h" => Some("1h"),
        "2h" => Some("2h"),
        "4h" => Some("4h"),
        "1d" => Some("1d"),
        _ => None,
    }
}

/// 与离线 `/api/chan/analyze` 的 `data` 结构保持一致，
/// 前端可以直接复用同一套 `drawChanTheory` 绘制逻辑。
#[derive(Serialize)]
struct RealtimeResult {
    symbol: String,
    resolution: String,
    version: u64,
    summary: Summary,
    raw_kline_list: Vec<WireBar>,
    bi_list: Vec<BiOut>,
    zs_list: Vec<ZsOut>,
    bsp_list: Vec<BspOut>,
}

#[derive(Serialize)]
struct Summary {
    raw_kline_count: usize,
    bi_count: usize,
    zs_count: usize,
    bsp_count: usize,
}

#[derive(Serialize)]
struct WireBar {
    idx: usize,
    time: String,
    open: f64,
    high: f64,
    low: f64,
    close: f64,
    volume: f64,
}

#[derive(Serialize)]
struct BiOut {
    idx: usize,
    dir: String,
    is_sure: bool,
    seg_idx: Option<usize>,
    begin_klu_idx: Option<usize>,
    end_klu_idx: Option<usize>,
    begin_time: Option<String>,
    end_time: Option<String>,
    begin_price: f64,
    end_price: f64,
}

#[derive(Serialize)]
struct ZsOut {
    idx: usize,
    begin_bi_idx: Option<usize>,
    end_bi_idx: Option<usize>,
    bi_in_idx: Option<usize>,
    bi_out_idx: Option<usize>,
    begin_time: Option<String>,
    end_time: Option<String>,
    low: f64,
    high: f64,
    peak_low: f64,
    peak_high: f64,
    bi_idx_list: Vec<usize>,
}

#[derive(Serialize)]
struct BspOut {
    idx: usize,
    bi_idx: Option<usize>,
    klu_idx: Option<usize>,
    time: Option<String>,
    price: Option<f64>,
    is_buy: bool,
    types: Vec<String>,
    is_sure: Option<bool>,
}

// ---------------------------------------------------------------------------
// 内部数据结构
// ---------------------------------------------------------------------------

#[derive(Debug, Clone, Copy)]
struct Bar {
    /// bar 开始时间（UTC 毫秒），同时也是窗口左端点。
    time_ms: i64,
    open: f64,
    high: f64,
    low: f64,
    close: f64,
    volume: f64,
}

/// 正在形成的 3 分钟窗口。
#[derive(Debug, Clone, Copy)]
struct FormingWindow {
    start_ms: i64,
    open: f64,
    high: f64,
    low: f64,
    close: f64,
    volume: f64,
}

impl FormingWindow {
    fn new(start_ms: i64, price: f64) -> Self {
        Self {
            start_ms,
            open: price,
            high: price,
            low: price,
            close: price,
            volume: 0.0,
        }
    }

    fn update(&mut self, price: f64) {
        self.high = self.high.max(price);
        self.low = self.low.min(price);
        self.close = price;
    }
}

enum Cmd {
    Subscribe {
        id: u64,
        symbol: String,
        resolution: String,
        sink: mpsc::UnboundedSender<String>,
    },
    Unsubscribe {
        id: u64,
    },
    Tick {
        symbol: String,
        price: f64,
        ts_ms: i64,
    },
    /// Complete bar update from the TradingView bridge.
    TvBar { symbol: String, resolution: String, bar: Bar },
    /// TwelveData WS reconnected; reconcile every active symbol as before.
    Resync,
    /// TradingView reported a reset for these specific symbols.
    TvResync(Vec<String>),
}

enum SubCmd {
    Add(String),
    Remove(String),
    AddResolution { symbol: String, resolution: String },
    RemoveResolution { symbol: String, resolution: String },
}

// >>> ws-slots-begin (单元测试通过 include! 抽取这一段，保持标记不变)

/// 申请一个 TwelveData WS 订阅名额的结果。
#[derive(Debug, Clone, PartialEq)]
enum SlotDecision {
    /// 该 symbol 已经占着名额。
    Held,
    /// 还有空位，直接订阅。
    Granted,
    /// 名额已满：先取消订阅 `victim`（最久没人看的），再订阅新的。
    GrantedAfterEvicting(String),
    /// 名额已满且每个 symbol 都有浏览器在看，无法订阅。
    Full,
}

/// TwelveData WS 的订阅名额（LRU）。Basic 套餐同时最多 8 个 symbol，每个占 1 个 WS credit。
/// `order` 按“最近一次被使用的时间”从旧到新排列。
struct WsSlots {
    order: Vec<String>,
    cap: usize,
}

impl WsSlots {
    fn new(cap: usize) -> Self {
        Self { order: Vec::new(), cap: cap.max(1) }
    }

    /// 标记 symbol 刚被使用过（有浏览器进入或离开时调用）。
    fn touch(&mut self, symbol: &str) {
        if let Some(pos) = self.order.iter().position(|s| s == symbol) {
            let held = self.order.remove(pos);
            self.order.push(held);
        }
    }

    /// 释放 symbol 占用的名额（空闲超时或被踢掉时调用）。
    fn remove(&mut self, symbol: &str) {
        self.order.retain(|s| s != symbol);
    }

    /// 为 `symbol` 申请名额；`in_use(s)` 返回 s 当前是否有浏览器在看（正在看的不能踢）。
    fn request(&mut self, symbol: &str, in_use: impl Fn(&str) -> bool) -> SlotDecision {
        if self.order.iter().any(|s| s == symbol) {
            self.touch(symbol);
            return SlotDecision::Held;
        }
        if self.order.len() < self.cap {
            self.order.push(symbol.to_string());
            return SlotDecision::Granted;
        }
        match self.order.iter().position(|s| !in_use(s)) {
            Some(pos) => {
                let victim = self.order.remove(pos);
                self.order.push(symbol.to_string());
                SlotDecision::GrantedAfterEvicting(victim)
            }
            None => SlotDecision::Full,
        }
    }
}

/// 是否已空闲超时：没有浏览器在看，且自最后一个浏览器离开起已超过 `idle_ms`（`idle_ms <= 0` 表示不超时）。
fn idle_expired(idle_since_ms: Option<i64>, subscribers: usize, now_ms: i64, idle_ms: i64) -> bool {
    idle_ms > 0 && subscribers == 0 && matches!(idle_since_ms, Some(since) if now_ms - since >= idle_ms)
}

// <<< ws-slots-end

struct Config {
    analyze_url: String,
    twelvedata_key: String,
    use_tv_ws: bool,
    tv_ws_url: String,
    tv_ws_token: String,
    http: reqwest::Client,
    gapfill: bool,
    database_url: String,
    /// TwelveData WS 同时订阅的 symbol 上限（Basic 套餐为 8），超出时按 LRU 踢掉最久没人看的。
    max_ws_symbols: usize,
    /// 最后一个浏览器离开后，空闲多久自动取消 TwelveData 订阅并释放内存状态（毫秒，0 = 不自动释放）。
    idle_unsubscribe_ms: i64,
}

/// 单个 symbol / resolution 的实时引擎状态。
struct SymbolState {
    symbol: String,
    resolution: String,
    bar_ms: i64,
    engine: ChanEngine,
    freq: CFreq,
    /// 已确认的 bar（按时间升序），索引与引擎 `klu.idx` 一一对应。
    bars: Vec<Bar>,
    last_bar_time: Option<i64>,
    window: Option<FormingWindow>,
    version: u64,
    subscribers: BTreeMap<u64, mpsc::UnboundedSender<String>>,
    /// Only fixed-watchlist states are eligible for the analyzer push.
    analyzer_enabled: bool,
    /// 已收盘但前面存在缺口、等待 REST 补洞的窗口（按时间升序）。
    held: Vec<FormingWindow>,
    backfill_attempts: u32,
    backfill_next_try_ms: i64,
    /// 最后一个浏览器离开的时间（毫秒）；有浏览器在看时为 None。
    idle_since_ms: Option<i64>,
}

impl SymbolState {
    fn new(symbol: String, resolution: &str, bars: Vec<Bar>) -> anyhow::Result<Self> {
        let (freq_name, bar_ms) = resolution_config(resolution)
            .ok_or_else(|| anyhow::anyhow!("unsupported realtime resolution: {resolution}"))?;
        let freq = CFreq::parse(freq_name)?;
        let mut engine = ChanEngine::new(analyze_config());
        for bar in &bars {
            let dt = DateTime::<Utc>::from_timestamp_millis(bar.time_ms)
                .with_context(|| format!("invalid bar timestamp: {}", bar.time_ms))?;
            engine.push_bar(
                freq,
                &BarData::new(dt, bar.open, bar.high, bar.low, bar.close, bar.volume),
            )?;
        }
        let last_bar_time = bars.last().map(|bar| bar.time_ms);
        Ok(Self {
            symbol,
            resolution: resolution.to_string(),
            bar_ms,
            engine,
            freq,
            bars,
            last_bar_time,
            window: None,
            version: 1,
            subscribers: BTreeMap::new(),
            analyzer_enabled: false,
            held: Vec::new(),
            backfill_attempts: 0,
            backfill_next_try_ms: 0,
            idle_since_ms: None,
        })
    }

    /// 处理一个 tick；返回 `true` 表示有一根 3m bar 已确认并写入引擎。
    fn on_tick(&mut self, price: f64, ts_ms: i64) -> bool {
        debug_log!(
            "[realtime] on_tick symbol={} price={} ts_ms={} last_bar_time={:?}",
            self.symbol, price, ts_ms, self.last_bar_time
        );
        
        if !price.is_finite() || price <= 0.0 {
            debug_log!("[realtime] on_tick rejected: invalid price");
            return false;
        }
        if !in_rth(ts_ms) {
            debug_log!("[realtime] on_tick rejected: not in RTH");
            return false;
        }

        let start_ms = ts_ms - ts_ms.rem_euclid(BAR_MS);
        debug_log!(
            "[realtime] on_tick: ts_ms={} BAR_MS={} rem={} start_ms={}",
            ts_ms, BAR_MS, ts_ms.rem_euclid(BAR_MS), start_ms
        );
        
        if let Some(last) = self.last_bar_time {
            if start_ms <= last {
                debug_log!(
                    "[realtime] on_tick rejected: already confirmed start_ms={} last={}",
                    start_ms, last
                );
                // 已经确认过的窗口，忽略迟到 tick。
                return false;
            }
        }

        if self.window.is_none() {
            debug_log!("[realtime] on_tick: new window start_ms={}", start_ms);
            self.window = Some(FormingWindow::new(start_ms, price));
            return false;
        }

        let window = self
            .window
            .as_mut()
            .expect("window was initialized above");
        if window.start_ms == start_ms {
            debug_log!("[realtime] on_tick: update window start_ms={}", start_ms);
            window.update(price);
            return false;
        }
        if start_ms < window.start_ms {
            debug_log!(
                "[realtime] on_tick rejected: out of order start_ms={} window_start={}",
                start_ms, window.start_ms
            );
            // 乱序 tick（时间早于当前窗口），忽略。
            return false;
        }

        debug_log!(
            "[realtime] on_tick: closing window start_ms={} -> new_window_start_ms={}",
            window.start_ms, start_ms
        );
        let closed = std::mem::replace(window, FormingWindow::new(start_ms, price));
        self.commit(closed)
    }

    fn on_tv_bar(&mut self, bar: Bar) -> bool {
        if ![bar.open, bar.high, bar.low, bar.close, bar.volume].iter().all(|v| v.is_finite())
            || [bar.open, bar.high, bar.low, bar.close].iter().any(|v| *v <= 0.0)
            || (self.resolution != "1D" && !in_rth(bar.time_ms))
        { return false; }
        // The TradingView bridge already labels each bar with its interval start.
        let start_ms = bar.time_ms;
        if matches!(self.last_bar_time, Some(last) if start_ms <= last) { return false; }
        let next = FormingWindow { start_ms, open: bar.open, high: bar.high, low: bar.low, close: bar.close, volume: bar.volume };
        match self.window {
            None => { self.window = Some(next); false }
            Some(current) if start_ms < current.start_ms => false,
            Some(current) if current.start_ms == start_ms => { self.window = Some(next); false }
            Some(current) => {
                let changed = self.commit(current);
                self.window = Some(next);
                changed
            }
        }
    }

    /// If the current window is older than the close grace period, commit it
    /// using its last observed price.
    fn flush_stale(&mut self, now_ms: i64) -> bool {
        let Some(window) = self.window else {
            return false;
        };
        if now_ms < window.start_ms + self.bar_ms + CLOSE_GRACE_MS {
            return false;
        }
        self.window = None;
        self.commit(window)
    }

    /// 一个 3m 窗口收盘。若它前面存在缺口，先暂存到 `held`，等 REST 补洞后再按序提交。
    fn commit(&mut self, window: FormingWindow) -> bool {
        if matches!(self.last_bar_time, Some(last) if window.start_ms <= last) {
            debug_log!(
                "[realtime] commit rejected: already confirmed start_ms={} symbol={}",
                window.start_ms, self.symbol
            );
            return false;
        }
        if !self.held.is_empty() || gap_before(self.last_bar_time, window.start_ms, self.bar_ms) {
            eprintln!(
                "[realtime] gap before {} (last={}), hold window and backfill symbol={}",
                et_time_string(window.start_ms),
                self.last_bar_time.map(et_time_string).unwrap_or_default(),
                self.symbol
            );
            if self.held.is_empty() {
                self.backfill_attempts = 0;
                self.backfill_next_try_ms = 0;
            }
            if !self.held.iter().any(|held| held.start_ms == window.start_ms) {
                self.held.push(window);
            }
            return false;
        }
        self.commit_unchecked(window_to_bar(window))
    }

    /// 是否有等待补洞的窗口，且已到重试时间。
    fn needs_backfill(&self, now_ms: i64) -> bool {
        !self.held.is_empty() && now_ms >= self.backfill_next_try_ms
    }

    /// 把 REST 1m（已按时间升序或乱序均可）重采样成 3m，补进引擎：
    ///   - 已收盘且“结算”完成（end + CLOSE_GRACE_MS <= now）的窗口：直接提交（带真实成交量）；
    ///   - `seed_forming` 为真时，把当前未收盘窗口已有的 1m 合并进 `FormingWindow`，
    ///     解决“中途接入 / 断线重连后第一根 bar 残缺”的问题。
    /// 返回提交的 bar 数。
    fn apply_backfill(&mut self, rest_1m: &[Bar], now_ms: i64, seed_forming: bool) -> usize {
        let mut committed = 0;
        for agg in resample_1m_to_3m(rest_1m) {
            if matches!(self.last_bar_time, Some(last) if agg.start_ms <= last) {
                continue;
            }
            let end_ms = agg.start_ms + self.bar_ms;
            if end_ms + CLOSE_GRACE_MS <= now_ms {
                let bar = Bar {
                    time_ms: agg.start_ms,
                    open: agg.open,
                    high: agg.high,
                    low: agg.low,
                    close: agg.close,
                    volume: agg.volume,
                };
                if self.commit_unchecked(bar) {
                    committed += 1;
                }
            } else if seed_forming && agg.start_ms <= now_ms && now_ms < end_ms {
                self.merge_forming(&agg);
            }
            // end <= now < end + GRACE 的窗口：REST 可能还缺最后一分钟，这里不提交；
            // 后面的窗口收盘时 `gap_before` 会发现缺口，再来补。
        }
        committed
    }

    /// 把 REST 里当前窗口已有的 1m 合并进形成中的窗口。
    fn merge_forming(&mut self, agg: &Agg3m) {
        match self.window.as_mut() {
            None => {
                self.window = Some(FormingWindow {
                    start_ms: agg.start_ms,
                    open: agg.open,
                    high: agg.high,
                    low: agg.low,
                    close: agg.close,
                    volume: agg.volume,
                });
            }
            Some(window) if window.start_ms == agg.start_ms => {
                // REST 含窗口第一分钟，则它的 open 才是真正的开盘价。
                if agg.first_minute_ms == agg.start_ms {
                    window.open = agg.open;
                }
                window.high = window.high.max(agg.high);
                window.low = window.low.min(agg.low);
                // close 保留 tick 的最新价。
            }
            Some(_) => {}
        }
    }

    /// 按序释放 `held`：已被 REST 提交的丢弃；缺口已补上的提交；
    /// `force` 为真时（重试用尽）即使仍有缺口也强制提交。
    fn release_held(&mut self, force: bool) -> usize {
        let mut released = 0;
        while let Some(&window) = self.held.first() {
            if matches!(self.last_bar_time, Some(last) if window.start_ms <= last) {
                self.held.remove(0);
                continue;
            }
            let gap = gap_before(self.last_bar_time, window.start_ms, self.bar_ms);
            if gap && !force {
                break;
            }
            self.held.remove(0);
            if gap {
                eprintln!(
                    "[realtime] WARN: backfill exhausted, committing {} with a gap symbol={}",
                    et_time_string(window.start_ms),
                    self.symbol
                );
            }
            if self.commit_unchecked(window_to_bar(window)) {
                released += 1;
            }
        }
        released
    }

    fn apply_resolution_backfill(&mut self, bars: &[Bar], now_ms: i64) -> usize {
        let mut ordered = bars.to_vec();
        ordered.sort_by_key(|bar| bar.time_ms);
        ordered.dedup_by_key(|bar| bar.time_ms);
        let mut committed = 0;
        for bar in ordered {
            if bar.time_ms + self.bar_ms + CLOSE_GRACE_MS > now_ms {
                continue;
            }
            if self.last_bar_time.map_or(false, |last| bar.time_ms <= last) {
                continue;
            }
            if self.commit_unchecked(bar) {
                committed += 1;
            }
        }
        committed + self.release_held(false)
    }

    /// 直接把 bar 推入引擎（不检查缺口）。
    fn commit_unchecked(&mut self, bar: Bar) -> bool {
        debug_log!(
            "[realtime] commit start_ms={} symbol={}",
            bar.time_ms, self.symbol
        );
        if let Some(last) = self.last_bar_time {
            if bar.time_ms <= last {
                debug_log!(
                    "[realtime] commit rejected: already confirmed start_ms={} last={}",
                    bar.time_ms, last
                );
                return false;
            }
        }
        let Some(dt) = DateTime::<Utc>::from_timestamp_millis(bar.time_ms) else {
            eprintln!(
                "[realtime] skip bar with invalid timestamp symbol={} time={}",
                self.symbol, bar.time_ms
            );
            return false;
        };
        match self
            .engine
            .push_bar(self.freq, &BarData::new(dt, bar.open, bar.high, bar.low, bar.close, bar.volume))
        {
            Ok(()) => {
                eprintln!(
                    "[realtime] commit success symbol={} time={} open={} high={} low={} close={}",
                    self.symbol,
                    et_time_string(bar.time_ms),
                    bar.open, bar.high, bar.low, bar.close
                );
                self.bars.push(bar);
                self.last_bar_time = Some(bar.time_ms);
                self.version += 1;
                true
            }
            Err(error) => {
                eprintln!(
                    "[realtime] push_bar failed symbol={} time={}: {error}",
                    self.symbol,
                    et_time_string(bar.time_ms)
                );
                false
            }
        }
    }

}

// ---------------------------------------------------------------------------
// 内部：TwelveData 订阅状态（已移至模块级以供 handle_twelvedata_text 使用）
// ---------------------------------------------------------------------------

// ---------------------------------------------------------------------------
// 时间工具
// ---------------------------------------------------------------------------

fn et_time_string(ms: i64) -> String {
    DateTime::<Utc>::from_timestamp_millis(ms)
        .map(|dt| dt.with_timezone(&New_York).format("%Y/%m/%d %H:%M").to_string())
        .unwrap_or_default()
}

fn et_minute_of_day(ms: i64) -> Option<i64> {
    let dt = DateTime::<Utc>::from_timestamp_millis(ms)?;
    let et = dt.with_timezone(&New_York);
    Some(i64::from(et.hour()) * 60 + i64::from(et.minute()))
}

fn in_rth(ms: i64) -> bool {
    matches!(et_minute_of_day(ms), Some(minute) if minute >= RTH_OPEN_MINUTE && minute < RTH_CLOSE_MINUTE)
}

/// 把「美东墙钟时间」解释为真实时间戳（跨夏令时安全）。
fn et_wall_to_utc_ms(naive: NaiveDateTime) -> Option<i64> {
    match New_York.from_local_datetime(&naive) {
        LocalResult::Single(dt) => Some(dt.timestamp_millis()),
        LocalResult::Ambiguous(earliest, _) => Some(earliest.timestamp_millis()),
        LocalResult::None => None,
    }
}

/// 解析离线接口 / TwelveData 返回的美东时间字符串。
fn parse_et_time_string(text: &str) -> Option<i64> {
    let text = text.trim();
    let naive = NaiveDateTime::parse_from_str(text, "%Y/%m/%d %H:%M")
        .or_else(|_| NaiveDateTime::parse_from_str(text, "%Y/%m/%d %H:%M:%S"))
        .or_else(|_| NaiveDateTime::parse_from_str(text, "%Y-%m-%d %H:%M:%S"))
        .or_else(|_| NaiveDateTime::parse_from_str(text, "%Y-%m-%d %H:%M"))
        .ok()?;
    et_wall_to_utc_ms(naive)
}

fn json_f64(value: Option<&Value>) -> Option<f64> {
    match value? {
        Value::Number(number) => number.as_f64(),
        Value::String(text) => text.trim().parse::<f64>().ok(),
        _ => None,
    }
}

// ---------------------------------------------------------------------------
// 内部：TwelveData 订阅状态（模块级以供 twelvedata_supervisor 使用）
// ---------------------------------------------------------------------------

#[derive(Clone, Copy, Debug)]
enum NextSubscribeState {
    None,
    Failed,
    Success,
}

struct NextSubscribe {
    state: NextSubscribeState,
    pending: Vec<String>,
}

// ---------------------------------------------------------------------------
// 补洞用的纯函数：1m -> 3m 重采样、缺口判断
// ---------------------------------------------------------------------------

// >>> backfill-helpers-begin (单元测试通过 include! 抽取这一段，保持标记不变)

/// 由若干根 1m 聚合出的 3m 窗口。
#[derive(Debug, Clone, Copy, PartialEq)]
struct Agg3m {
    start_ms: i64,
    open: f64,
    high: f64,
    low: f64,
    close: f64,
    volume: f64,
    /// 窗口内最早一根 1m 的起始时间；等于 `start_ms` 才说明 `open` 是真正的开盘价。
    first_minute_ms: i64,
}

/// 把 1m bar 重采样成 3m 窗口（窗口标签 = 起始时间，仅保留 RTH 内的分钟）。
/// open=最早一分钟的 open，high/low=极值，close=最晚一分钟的 close，volume=求和。
fn resample_1m_to_3m(rows: &[Bar]) -> Vec<Agg3m> {
    let mut sorted: Vec<Bar> = rows.iter().copied().filter(|bar| in_rth(bar.time_ms)).collect();
    sorted.sort_by_key(|bar| bar.time_ms);
    sorted.dedup_by_key(|bar| bar.time_ms);

    let mut out: Vec<Agg3m> = Vec::new();
    for bar in sorted {
        let start_ms = bar.time_ms - bar.time_ms.rem_euclid(BAR_MS);
        match out.last_mut() {
            Some(agg) if agg.start_ms == start_ms => {
                agg.high = agg.high.max(bar.high);
                agg.low = agg.low.min(bar.low);
                agg.close = bar.close;
                agg.volume += bar.volume;
            }
            _ => out.push(Agg3m {
                start_ms,
                open: bar.open,
                high: bar.high,
                low: bar.low,
                close: bar.close,
                volume: bar.volume,
                first_minute_ms: bar.time_ms,
            }),
        }
    }
    out
}

/// 毫秒时间戳对应的美东日期。
fn et_date_of(ms: i64) -> Option<NaiveDate> {
    Some(DateTime::<Utc>::from_timestamp_millis(ms)?.with_timezone(&New_York).date_naive())
}

/// REST 补洞要取的交易日（美东日期）：只取“今天”，且已过 09:30、是工作日才有意义。
/// 盘前 / 周末返回 None（没有当天盘中数据可补）；节假日会拿到空数据或错误，由调用方记日志。
fn rest_session_date(now_ms: i64) -> Option<NaiveDate> {
    let et = DateTime::<Utc>::from_timestamp_millis(now_ms)?.with_timezone(&New_York);
    if matches!(et.weekday(), Weekday::Sat | Weekday::Sun) {
        return None;
    }
    if i64::from(et.hour()) * 60 + i64::from(et.minute()) < RTH_OPEN_MINUTE {
        return None;
    }
    Some(et.date_naive())
}

/// 是否属于 `date` 这个美东交易日的 RTH（09:30–16:00）分钟。
fn is_session_minute(ms: i64, date: NaiveDate) -> bool {
    in_rth(ms) && et_date_of(ms) == Some(date)
}

/// 窗口 `start_ms` 前面是否缺了同一交易日内的 bar。
/// RTH 内窗口是连续的（09:30, 09:33 … 15:57），所以只要不是当日第一个窗口，
/// 前一个窗口 `start_ms - BAR_MS` 就必须已经提交过。
/// 当日第一个窗口（09:30）前面没有同日窗口，不算缺口；跨日缺失交给暖机阶段补。
fn gap_before(last_bar_time: Option<i64>, start_ms: i64, bar_ms: i64) -> bool {
    let Some(last) = last_bar_time else {
        return false;
    };
    if et_minute_of_day(start_ms) == Some(RTH_OPEN_MINUTE) {
        return false;
    }
    // 日线是交易日序列，周末/假期不是缺口，不能按自然日间隔判 gap。
    if bar_ms >= 86_400_000 {
        return false;
    }
    last < start_ms - bar_ms
}

fn window_to_bar(window: FormingWindow) -> Bar {
    Bar {
        time_ms: window.start_ms,
        open: window.open,
        high: window.high,
        low: window.low,
        close: window.close,
        volume: window.volume,
    }
}

// <<< backfill-helpers-end

// ---------------------------------------------------------------------------
// 暖机：离线全量 + REST 补洞
// ---------------------------------------------------------------------------

async fn warm_up(config: &Config, symbol: &str) -> anyhow::Result<SymbolState> {
    // 优先从数据库读取 3m 数据
    let mut bars = match connect_db(&config.database_url).await {
        Ok(client) => match fetch_kline_from_db(&client, symbol, "3").await {
            Ok(bars) => bars,
            Err(error) => {
                eprintln!("[warmup] database fetch failed symbol={symbol}: {error:#}");
                Vec::new()
            }
        },
        Err(error) => {
            eprintln!("[warmup] database connection failed symbol={symbol}: {error:#}");
            Vec::new()
        }
    };
    
    let last_offline = bars.last().map(|bar| bar.time_ms);
    println!("[warmup] database loaded symbol={symbol} bars={} last={}", 
        bars.len(),
        last_offline.map(|t| et_time_string(t)).unwrap_or_default()
    );

    bars.sort_by_key(|bar| bar.time_ms);
    bars.dedup_by_key(|bar| bar.time_ms);

    println!(
        "[warmup] symbol={symbol} total_bars={} last={}",
        bars.len(),
        bars.last().map(|bar| et_time_string(bar.time_ms)).unwrap_or_default()
    );

    let mut state = SymbolState::new(symbol.to_string(), "3", bars)?;

    // DB 是离线表（次日北京时间 8 点后才更新），盘中没有当天数据。
    // 用 REST 1m 重采样成 3m，补上 DB 最后一根之后所有已走完的窗口，
    // 并用当前未收盘窗口已有的 1m 初始化 FormingWindow，让 tick 接着往下更新。
    let now_ms = Utc::now().timestamp_millis();
    if !config.gapfill || config.twelvedata_key.is_empty() {
        println!("[warmup] REST backfill disabled (gapfill off or TWELVEDATA_APIKEY empty)");
    } else if let Some(session_date) = rest_session_date(now_ms) {
        match fetch_rest_1m(&config.http, &config.twelvedata_key, symbol, session_date).await {
            Ok(rest) => {
                let filled = state.apply_backfill(&rest, now_ms, true);
                println!(
                    "[warmup] REST backfill symbol={symbol} filled={filled} forming={:?} last={}",
                    state.window.map(|window| et_time_string(window.start_ms)),
                    state.last_bar_time.map(et_time_string).unwrap_or_default()
                );
            }
            Err(error) => {
                eprintln!("[warmup] REST backfill failed symbol={symbol}: {error:#}");
            }
        }
    } else {
        println!("[warmup] REST backfill skipped: not a weekday session or before 09:30 ET");
    }

    Ok(state)
}

/// Browser-only warmup for non-3m intervals. This deliberately does not touch
/// the pinned watchlist's existing 3m database / REST warmup path.
async fn warm_up_browser_resolution(
    config: &Config,
    symbol: &str,
    resolution: &str,
) -> anyhow::Result<SymbolState> {
    // Match the existing 3m warmup shape: read closed bars directly from kline,
    // using the requested lowercase DB level and its own interval duration.
    let client = connect_db(&config.database_url).await?;
    let mut bars = fetch_kline_from_db(&client, symbol, resolution).await?;
    bars.sort_by_key(|bar| bar.time_ms);
    bars.dedup_by_key(|bar| bar.time_ms);
    SymbolState::new(symbol.to_string(), resolution, bars)
}

/// 补洞一轮：拉 REST 1m -> 重采样 -> 提交缺口窗口 -> 释放 `held`。
/// 返回提交到引擎的 bar 数（>0 时调用方需要 broadcast）。
async fn backfill_cycle(config: &Config, state: &mut SymbolState, seed_forming: bool) -> usize {
    if !config.gapfill || config.twelvedata_key.is_empty() {
        return state.release_held(true);
    }
    let now_ms = Utc::now().timestamp_millis();
    let Some(session_date) = rest_session_date(now_ms) else {
        // 盘前 / 周末没有当天盘中数据可补；held 里的窗口直接放行。
        return state.release_held(true);
    };
    state.backfill_attempts += 1;
    let committed = match fetch_rest_1m(&config.http, &config.twelvedata_key, &state.symbol, session_date).await {
        Ok(rest) => state.apply_backfill(&rest, now_ms, seed_forming),
        Err(error) => {
            eprintln!(
                "[backfill] REST failed symbol={} attempt={}: {error:#}",
                state.symbol, state.backfill_attempts
            );
            0
        }
    };
    let force = state.backfill_attempts >= MAX_BACKFILL_ATTEMPTS;
    let released = state.release_held(force);
    if !state.held.is_empty() {
        state.backfill_next_try_ms = now_ms + BACKFILL_RETRY_MS;
    }
    committed + released
}

/// Reconcile a browser-only interval from the same multi-resolution analyze
/// endpoint used to seed that interval. This path never calls the watchlist's
/// 3m REST/tick backfill code or the analyzer push path.
async fn backfill_browser_state(
    config: &Config,
    state: &mut SymbolState,
    resolution: &str,
) -> usize {
    state.backfill_attempts += 1;
    let now_ms = Utc::now().timestamp_millis();
    let committed = match fetch_offline_bars(&config.http, &config.analyze_url, &state.symbol, resolution).await {
        Ok(bars) => state.apply_resolution_backfill(&bars, now_ms),
        Err(error) => {
            eprintln!("[backfill] analyze failed symbol={} resolution={resolution}: {error:#}", state.symbol);
            0
        }
    };
    // 与 3m 的 backfill_cycle 一致：重试耗尽后强制放行 held，
    // 补不上的缺口最多卡约一分钟，不永久冻结、也不一直刷 analyze。
    let force = state.backfill_attempts >= MAX_BACKFILL_ATTEMPTS;
    let released = state.release_held(force);
    if state.held.is_empty() {
        state.backfill_attempts = 0;
    } else {
        state.backfill_next_try_ms = now_ms + BACKFILL_RETRY_MS;
    }
    committed + released
}

async fn fetch_offline_bars(
    http: &reqwest::Client,
    analyze_url: &str,
    symbol: &str,
    resolution: &str,
) -> anyhow::Result<Vec<Bar>> {
    let level = analyze_level(resolution)
        .ok_or_else(|| anyhow::anyhow!("unsupported realtime resolution: {resolution}"))?;
    let body = json!({ "code": symbol, "level": level });
    let response = http
        .post(analyze_url)
        .json(&body)
        .timeout(Duration::from_secs(60))
        .send()
        .await
        .with_context(|| format!("analyze request failed for {symbol}"))?;
    let status = response.status();
    let text = response
        .text()
        .await
        .context("failed to read analyze response body")?;
    anyhow::ensure!(status.is_success(), "analyze HTTP {status}: {text}");

    let payload: Value = serde_json::from_str(&text).context("invalid analyze JSON")?;
    let code = payload.get("code").and_then(Value::as_i64).unwrap_or(-1);
    anyhow::ensure!(
        code == 0,
        "analyze error: {}",
        payload
            .get("message")
            .and_then(Value::as_str)
            .unwrap_or("unknown error")
    );

    let rows = payload
        .pointer("/data/raw_kline_list")
        .and_then(Value::as_array)
        .context("analyze response missing data.raw_kline_list")?;

    let mut bars = Vec::with_capacity(rows.len());
    for row in rows {
        let Some(time) = row.get("time").and_then(Value::as_str) else {
            continue;
        };
        let (Some(open), Some(high), Some(low), Some(close)) = (
            json_f64(row.get("open")),
            json_f64(row.get("high")),
            json_f64(row.get("low")),
            json_f64(row.get("close")),
        ) else {
            continue;
        };
        let Some(time_ms) = parse_et_time_string(time) else {
            continue;
        };
        bars.push(Bar {
            time_ms,
            open,
            high,
            low,
            close,
            volume: json_f64(row.get("volume")).unwrap_or(0.0),
        });
    }
    bars.sort_by_key(|bar| bar.time_ms);
    Ok(bars)
}

// ---------------------------------------------------------------------------
// 从数据库直接读取 3m K 线数据
// ---------------------------------------------------------------------------

/// 从 kline 表读取指定 symbol / resolution 的已收盘 bars。
async fn fetch_kline_from_db(client: &Client, symbol: &str, resolution: &str) -> anyhow::Result<Vec<Bar>> {
    let level = analyze_level(resolution)
        .ok_or_else(|| anyhow::anyhow!("unsupported database resolution: {resolution}"))?;
    let bar_minutes = (resolution_config(resolution).unwrap().1 / 60_000) as i32;
    println!("[warmup] fetching {level} kline from database for symbol={symbol}");
    
    let now_et = Utc::now().with_timezone(&New_York).naive_local();
    
    const SQL: &str = r#"
        SELECT "time", 
               open::double precision, 
               high::double precision, 
               low::double precision, 
               close::double precision, 
               volume
        FROM kline
        WHERE code = $1 AND level = $2
          AND "time" + ($3 * interval '1 minute') <= $4
        ORDER BY "time" ASC
    "#;
    
    let rows = client
        .query_typed(SQL, &[
            (&symbol, Type::TEXT),
            (&level, Type::TEXT),
            (&bar_minutes, Type::INT4),
            (&now_et, Type::TIMESTAMP),
        ])
        .await
        .with_context(|| format!("failed to query kline for {symbol} {level}"))?;
    
    let count = rows.len();
    println!("[warmup] fetched {count} closed {level} bars from database for symbol={symbol}");
    
    let mut bars = Vec::with_capacity(count);
    for row in rows {
        let time: NaiveDateTime = row.get("time");
        // kline."time" 存的是美东墙钟 naive 时间，必须先换算成真实 UTC 毫秒，
        // 否则和 TwelveData tick（真 UTC）不在同一时间轴上，
        // 输出给前端的 et_time_string 也会整体偏移 4/5 小时。
        let Some(time_ms) = et_wall_to_utc_ms(time) else {
            eprintln!(
                "[warmup] skip ambiguous kline time symbol={symbol} time={time}"
            );
            continue;
        };
        
        let open: f64 = row.get(1);
        let high: f64 = row.get(2);
        let low: f64 = row.get(3);
        let close: f64 = row.get(4);
        let volume: i64 = row.get(5);
        
        bars.push(Bar {
            time_ms,
            open,
            high,
            low,
            close,
            volume: volume as f64,
        });
    }
    
    Ok(bars)
}

async fn connect_db(database_url: &str) -> anyhow::Result<Client> {
    let config = database_url.parse::<tokio_postgres::Config>()?;
    let (client, connection) = config
        .connect(tokio_postgres::NoTls)
        .await
        .context("failed to connect to PostgreSQL")?;
    
    // Spawn the connection in background
    tokio::spawn(async move {
        if let Err(err) = connection.await {
            eprintln!("postgres connection error: {err}");
        }
    });
    
    Ok(client)
}

/// 取 `session_date`（美东交易日）盘中 09:30–16:00 的 1m K 线，不含盘前 / 盘后 / 夜盘。
/// 三道保险：prepost=false；start_date/end_date 限定当天 09:30–15:59（美东，随 timezone 解释）；
/// 返回后再按「美东日期 + RTH」过滤一遍。
async fn fetch_rest_1m(
    http: &reqwest::Client,
    api_key: &str,
    symbol: &str,
    session_date: NaiveDate,
) -> anyhow::Result<Vec<Bar>> {
    println!("[twelvedata] fetching 1m data for symbol={symbol} session={session_date}");
    let start_date = format!("{}T09:30:00", session_date.format("%Y-%m-%d"));
    let end_date = format!("{}T15:59:00", session_date.format("%Y-%m-%d"));
    let response = http
        .get(format!("{TWELVEDATA_REST}/time_series"))
        .query(&[
            ("symbol", symbol),
            ("interval", "1min"),
            ("start_date", start_date.as_str()),
            ("end_date", end_date.as_str()),
            ("prepost", "false"),
            ("outputsize", "5000"),
            ("timezone", "America/New_York"),
            ("format", "JSON"),
            ("apikey", api_key),
        ])
        .timeout(Duration::from_secs(30))
        .send()
        .await
        .context("twelveData time_series request failed")?;
    let status = response.status();
    let text = response
        .text()
        .await
        .context("failed to read twelveData response body")?;
    println!("[twelvedata] 1m fetch status={status} symbol={symbol} len={}", text.len());
    anyhow::ensure!(status.is_success(), "twelveData HTTP {status}: {text}");

    let payload: Value = serde_json::from_str(&text).context("invalid twelveData JSON")?;
    anyhow::ensure!(
        payload.get("status").and_then(Value::as_str) == Some("ok"),
        "twelveData error: {text}"
    );

    let rows = payload
        .get("values")
        .and_then(Value::as_array)
        .context("twelveData response missing values")?;
    println!("[twelvedata] 1m rows={}", rows.len());

    let mut bars = Vec::with_capacity(rows.len());
    for row in rows {
        let Some(datetime) = row.get("datetime").and_then(Value::as_str) else {
            continue;
        };
        let (Some(open), Some(high), Some(low), Some(close)) = (
            json_f64(row.get("open")),
            json_f64(row.get("high")),
            json_f64(row.get("low")),
            json_f64(row.get("close")),
        ) else {
            continue;
        };
        let Some(time_ms) = parse_et_time_string(datetime) else {
            continue;
        };
        if !is_session_minute(time_ms, session_date) {
            continue;
        }
        bars.push(Bar {
            time_ms,
            open,
            high,
            low,
            close,
            volume: json_f64(row.get("volume")).unwrap_or(0.0),
        });
    }
    bars.sort_by_key(|bar| bar.time_ms);
    println!("[twelvedata] 1m bars={} (RTH only, session={session_date})", bars.len());
    Ok(bars)
}

// ---------------------------------------------------------------------------
// 结果快照
// ---------------------------------------------------------------------------

fn make_result(state: &SymbolState, resolution: &str) -> RealtimeResult {
    let ctx = state.engine.context();

    let raw_kline_list = state
        .bars
        .iter()
        .enumerate()
        .map(|(idx, bar)| WireBar {
            idx,
            time: et_time_string(bar.time_ms),
            open: bar.open,
            high: bar.high,
            low: bar.low,
            close: bar.close,
            volume: bar.volume,
        })
        .collect::<Vec<_>>();

    let bi_list = ctx
        .core
        .bis
        .iter()
        .map(|bi| {
            let begin = bi.get_begin_klu(&ctx.core).ok();
            let end = bi.get_end_klu(&ctx.core).ok();
            BiOut {
                idx: bi.idx,
                dir: format!("{:?}", bi.dir()),
                is_sure: bi.is_sure,
                seg_idx: bi.seg_idx,
                begin_klu_idx: begin.map(|klu| klu.idx),
                end_klu_idx: end.map(|klu| klu.idx),
                begin_time: begin.map(|klu| et_time_string(klu.time)),
                end_time: end.map(|klu| et_time_string(klu.time)),
                begin_price: bi.get_begin_val(&ctx.core),
                end_price: bi.get_end_val(&ctx.core),
            }
        })
        .collect::<Vec<_>>();

    let zs_list = ctx
        .core
        .bzs
        .iter()
        .enumerate()
        .map(|(idx, zs)| ZsOut {
            idx,
            begin_bi_idx: Some(zs.begin_element_id),
            end_bi_idx: Some(zs.end_element_id),
            bi_in_idx: zs.bi_in_id,
            bi_out_idx: zs.bi_out_id,
            begin_time: ctx.klus.get(zs.begin_klu_id).map(|klu| et_time_string(klu.time)),
            end_time: ctx.klus.get(zs.end_klu_id).map(|klu| et_time_string(klu.time)),
            low: zs.low,
            high: zs.high,
            peak_low: zs.peak_low,
            peak_high: zs.peak_high,
            bi_idx_list: zs.element_list.iter().map(|&item| item as usize).collect(),
        })
        .collect::<Vec<_>>();

    let bsp_list = state
        .engine
        .get_bsp_list()
        .iter()
        .enumerate()
        .map(|(idx, bsp)| {
            let klu = ctx.klus.get(bsp.klu_idx);
            BspOut {
                idx,
                bi_idx: Some(bsp.element),
                klu_idx: Some(bsp.klu_idx),
                time: klu.map(|item| et_time_string(item.time)),
                price: klu.map(|item| item.close),
                is_buy: bsp.is_buy,
                types: bsp.types.iter().map(|kind| format!("{kind:?}")).collect(),
                is_sure: ctx.core.bis.get(bsp.element).map(|bi| bi.is_sure),
            }
        })
        .collect::<Vec<_>>();

    RealtimeResult {
        symbol: state.symbol.clone(),
        resolution: resolution.to_string(),
        version: state.version,
        summary: Summary {
            raw_kline_count: raw_kline_list.len(),
            bi_count: bi_list.len(),
            zs_count: zs_list.len(),
            bsp_count: bsp_list.len(),
        },
        raw_kline_list,
        bi_list,
        zs_list,
        bsp_list,
    }
}

// ---------------------------------------------------------------------------
// 可选功能：把每次生成的结果异步推给 realtime_analyze_api（笔 / 买卖点通知服务）
//
// - 只有同时配置了 REALTIME_ANALYZER_URL 和 REALTIME_ANALYZER_SECRET 才启用，否则完全不生效。
// - 推送的就是发给浏览器的同一份 JSON（broadcast 里已经序列化好了），这里不做任何额外计算。
// - actor 线程里只做一次非阻塞的 channel send；真正的 HTTP 请求在主 runtime 的后台任务里完成，
//   所以对方变慢、挂掉都不会影响计算和浏览器推送。
// - 后台任务如果积压，同一个股票只保留最新一份（快照是“状态”，旧的不再有意义）。
// - 推送失败只打一行日志，不重试；下一根 K 线会再推一份完整的最新状态。
// ---------------------------------------------------------------------------

// >>> analyzer-push-begin (单元测试通过 include! 抽取这一段，保持标记不变)

struct AnalyzerPush {
    symbol: String,
    payload: String,
}

static ANALYZER_TX: std::sync::OnceLock<mpsc::UnboundedSender<AnalyzerPush>> = std::sync::OnceLock::new();

/// 未启用时只是一次 `OnceLock::get`，几乎没有开销。
fn push_to_analyzer(symbol: &str, payload: &str) {
    if let Some(tx) = ANALYZER_TX.get() {
        let _ = tx.send(AnalyzerPush {
            symbol: symbol.to_string(),
            payload: payload.to_string(),
        });
    }
}

async fn analyzer_push_worker(
    url: String,
    secret: String,
    mut rx: mpsc::UnboundedReceiver<AnalyzerPush>,
) {
    let http = match reqwest::Client::builder()
        .timeout(Duration::from_secs(20))
        .build()
    {
        Ok(http) => http,
        Err(error) => {
            eprintln!("[analyzer] failed to build HTTP client, push disabled: {error}");
            return;
        }
    };
    while let Some(first) = rx.recv().await {
        // 把已经排队的取出来，同一个股票只留最新一份
        let mut latest: BTreeMap<String, String> = BTreeMap::new();
        latest.insert(first.symbol, first.payload);
        while let Ok(more) = rx.try_recv() {
            latest.insert(more.symbol, more.payload);
        }
        for (symbol, payload) in latest {
            let size_kb = payload.len() / 1024;
            let result = http
                .post(&url)
                .bearer_auth(&secret)
                .header("Content-Type", "application/json")
                .body(payload)
                .send()
                .await;
            match result {
                Ok(response) if response.status().is_success() => {
                    debug_log!("[analyzer] pushed symbol={symbol} {size_kb}KB -> {}", response.status());
                }
                Ok(response) => {
                    eprintln!("[analyzer] push rejected symbol={symbol}: HTTP {}", response.status());
                }
                Err(error) => {
                    eprintln!("[analyzer] push failed symbol={symbol}: {error}");
                }
            }
        }
    }
}

// <<< analyzer-push-end

fn broadcast(state: &mut SymbolState) {
    let analyzer_enabled = state.analyzer_enabled;
    // 8005 按 payload 的 resolution 判 level，只认 "3m"；传 "3" 会被静默 ignored。
    // 旧版 broadcast 写死 make_result(state, "3m")，这里恢复旧契约。
    broadcast_result(state, "3m", analyzer_enabled);
}

fn broadcast_without_analyzer(state: &mut SymbolState, resolution: &str) {
    broadcast_result(state, resolution, false);
}

fn broadcast_result(state: &mut SymbolState, resolution: &str, push_analyzer: bool) {
    let payload = match serde_json::to_string(&make_result(state, resolution)) {
        Ok(payload) => payload,
        Err(error) => {
            eprintln!("[realtime] serialize failed symbol={}: {error}", state.symbol);
            return;
        }
    };

    let mut stale = Vec::new();
    for (id, sink) in &state.subscribers {
        if sink.send(payload.clone()).is_err() {
            stale.push(*id);
        }
    }
    for id in stale {
        state.subscribers.remove(&id);
    }

    if push_analyzer {
        push_to_analyzer(&state.symbol, &payload);
    }

    println!(
        "[realtime] pushed symbol={} version={} bars={}",
        state.symbol,
        state.version,
        state.bars.len()
    );
}

fn error_payload(message: &str) -> String {
    json!({ "type": "error", "message": message }).to_string()
}

// ---------------------------------------------------------------------------
// 浏览器会话
// ---------------------------------------------------------------------------

async fn health() -> &'static str {
    "ok"
}

async fn stream(
    State(state): State<AppState>,
    Query(query): Query<SubscribeQuery>,
    ws: WebSocketUpgrade,
) -> impl IntoResponse {
    ws.on_upgrade(move |socket| handle_browser(socket, state, query))
}

async fn handle_browser(socket: WebSocket, state: AppState, query: SubscribeQuery) {
    use tokio::time::{self, Instant};

    // 每 25 秒发送一次 WebSocket Ping；60 秒未收到 Pong 则断开连接。
    const HEARTBEAT_INTERVAL_SECS: u64 = 25;
    const HEARTBEAT_TIMEOUT_SECS: u64 = 60;

    let symbol = normalize_symbol(&query.symbol);

    if symbol.is_empty() {
        let (mut sender, _) = socket.split();
        let _ = sender
            .send(Message::Text(error_payload("symbol is required").into()))
            .await;
        return;
    }

    let Some((_, _)) = resolution_config(&query.resolution) else {
        let (mut sender, _) = socket.split();
        let _ = sender
            .send(Message::Text(
                error_payload("unsupported resolution for the realtime API").into(),
            ))
            .await;
        return;
    };

    let resolution = normalize_resolution(&query.resolution);
    let id = NEXT_SUBSCRIBER_ID.fetch_add(1, Ordering::Relaxed);
    let (sink, mut updates) = mpsc::unbounded_channel::<String>();

    if state
        .cmd_tx
        .send(Cmd::Subscribe {
            id,
            symbol: symbol.clone(),
            resolution: resolution.clone(),
            sink,
        })
        .is_err()
    {
        eprintln!(
            "[realtime] subscribe command failed id={id} symbol={symbol}"
        );
        return;
    }

    println!(
        "[realtime] browser connected id={id} symbol={symbol} resolution={resolution}"
    );

    // 将 WebSocket 拆分为独立的发送端和接收端，避免 select! 中同时借用 socket。
    let (mut sender, mut receiver) = socket.split();

    let mut heartbeat = time::interval_at(
        Instant::now() + Duration::from_secs(HEARTBEAT_INTERVAL_SECS),
        Duration::from_secs(HEARTBEAT_INTERVAL_SECS),
    );
    heartbeat.set_missed_tick_behavior(MissedTickBehavior::Delay);

    let mut last_pong = Instant::now();

    loop {
        tokio::select! {
            // 接收行情更新并推送给浏览器。
            update = updates.recv() => {
                match update {
                    Some(text) => {
                        if let Err(error) = sender.send(Message::Text(text.into())).await {
                            eprintln!(
                                "[realtime] send update failed id={id} symbol={symbol} error={error}"
                            );
                            break;
                        }
                    }
                    None => {
                        eprintln!(
                            "[realtime] update channel closed id={id} symbol={symbol}"
                        );
                        break;
                    }
                }
            }

            // 接收浏览器发来的 WebSocket 控制帧和其他消息。
            incoming = receiver.next() => {
                match incoming {
                    Some(Ok(Message::Close(frame))) => {
                        if let Some(frame) = frame {
                            println!(
                                "[realtime] browser close frame id={id} symbol={symbol} code={} reason={}",
                                frame.code,
                                frame.reason
                            );
                        } else {
                            println!(
                                "[realtime] browser sent close id={id} symbol={symbol}"
                            );
                        }
                        break;
                    }
                    Some(Ok(Message::Ping(payload))) => {
                        if let Err(error) = sender.send(Message::Pong(payload)).await {
                            eprintln!(
                                "[realtime] pong response failed id={id} symbol={symbol} error={error}"
                            );
                            break;
                        }
                    }
                    Some(Ok(Message::Pong(_))) => {
                        last_pong = Instant::now();
                    }
                    Some(Ok(_)) => {}
                    Some(Err(error)) => {
                        eprintln!(
                            "[realtime] websocket receive error id={id} symbol={symbol} error={error}"
                        );
                        break;
                    }
                    None => {
                        println!(
                            "[realtime] websocket stream ended id={id} symbol={symbol}"
                        );
                        break;
                    }
                }
            }

            // 定时发送 Ping，并检查最近一次 Pong 是否超时。
            _ = heartbeat.tick() => {
                let elapsed = last_pong.elapsed();
                if elapsed > Duration::from_secs(HEARTBEAT_TIMEOUT_SECS) {
                    eprintln!(
                        "[realtime] heartbeat timeout id={id} symbol={symbol} last_pong_ago={}s",
                        elapsed.as_secs()
                    );
                    break;
                }

                if let Err(error) = sender.send(Message::Ping(Vec::new().into())).await {
                    eprintln!(
                        "[realtime] ping send failed id={id} symbol={symbol} error={error}"
                    );
                    break;
                }

                debug_log!(
                    "[realtime] heartbeat ping sent id={id} symbol={symbol}"
                );
            }
        }
    }

    let _ = state.cmd_tx.send(Cmd::Unsubscribe { id });
    println!("[realtime] browser disconnected id={id} symbol={symbol}");
}

fn normalize_symbol(raw: &str) -> String {
    let upper = raw.trim().to_ascii_uppercase();
    let bare = upper.rsplit(':').next().unwrap_or(&upper);
    bare.split('.').next().unwrap_or(bare).to_string()
}

fn is_realtime_resolution(resolution: &str) -> bool {
    resolution_config(resolution).is_some()
}

fn normalize_resolution(resolution: &str) -> String {
    canonical_resolution(resolution).unwrap_or(resolution).to_string()
}

// ---------------------------------------------------------------------------
// 关注列表（固定订阅）：不依赖浏览器，启动后一直订阅并计算，信号照常推给 realtime_analyze_api
//
// 环境变量（都可选；不配 REALTIME_WATCHLIST 就完全不启用，行为和以前一样）：
//   REALTIME_WATCHLIST='[{"ip":"203.0.113.10","symbols":["QQQ","SPY"]}]'
//   固定订阅股票按目标 IP 分组；[] 表示禁用固定关注
//   REALTIME_REWARM_ET=09:13               每个交易日（周一到周五）美东这个时刻，把固定股票的状态
//                                          丢掉并从数据库重新暖机；必须早于 09:30，默认 09:13
//
// 做法：给固定股票挂一个“永远在线”的占位订阅者。现有逻辑里 `subscribers` 非空就代表“有人在看”，
// 所以它们自然不会被空闲释放（REALTIME_IDLE_MINUTES）、名额满时也不会被当成可以踢掉的对象，
// 浏览器进来 / 离开也不会触发重新暖机或取消订阅——不需要改动任何已有的判断。
// 只有 09:30–16:00 的数据进入 K 线：tick 在 on_tick 里按时段过滤，REST 补洞只取当天盘中。
// ---------------------------------------------------------------------------

// Cloudflare's public Origin CA RSA root (not any server's leaf certificate).
// Source: https://developers.cloudflare.com/ssl/static/origin_ca_rsa_root.pem
// Keep the normal WebPKI roots as well, since non-pinned/default connections may
// still terminate at a publicly trusted Cloudflare edge certificate.
const CLOUDFLARE_ORIGIN_CA_ROOT_PEM: &str = "-----BEGIN CERTIFICATE-----\n\
MIIEADCCAuigAwIBAgIID+rOSdTGfGcwDQYJKoZIhvcNAQELBQAwgYsxCzAJBgNV\n\
BAYTAlVTMRkwFwYDVQQKExBDbG91ZEZsYXJlLCBJbmMuMTQwMgYDVQQLEytDbG91\n\
ZEZsYXJlIE9yaWdpbiBTU0wgQ2VydGlmaWNhdGUgQXV0aG9yaXR5MRYwFAYDVQQH\n\
Ew1TYW4gRnJhbmNpc2NvMRMwEQYDVQQIEwpDYWxpZm9ybmlhMB4XDTE5MDgyMzIx\n\
MDgwMFoXDTI5MDgxNTE3MDAwMFowgYsxCzAJBgNVBAYTAlVTMRkwFwYDVQQKExBD\n\
bG91ZEZsYXJlLCBJbmMuMTQwMgYDVQQLEytDbG91ZEZsYXJlIE9yaWdpbiBTU0wg\n\
Q2VydGlmaWNhdGUgQXV0aG9yaXR5MRYwFAYDVQQHEw1TYW4gRnJhbmNpc2NvMRMw\n\
EQYDVQQIEwpDYWxpZm9ybmlhMIIBIjANBgkqhkiG9w0BAQEFAAOCAQ8AMIIBCgKC\n\
AQEAwEiVZ/UoQpHmFsHvk5isBxRehukP8DG9JhFev3WZtG76WoTthvLJFRKFCHXm\n\
V6Z5/66Z4S09mgsUuFwvJzMnE6Ej6yIsYNCb9r9QORa8BdhrkNn6kdTly3mdnykb\n\
OomnwbUfLlExVgNdlP0XoRoeMwbQ4598foiHblO2B/LKuNfJzAMfS7oZe34b+vLB\n\
yrP/1bgCSLdc1AxQc1AC0EsQQhgcyTJNgnG4va1c7ogPlwKyhbDyZ4e59N5lbYPJ\n\
SmXI/cAe3jXj1FBLJZkwnoDKe0v13xeF+nF32smSH0qB7aJX2tBMW4TWtFPmzs5I\n\
lwrFSySWAdwYdgxw180yKU0dvwIDAQABo2YwZDAOBgNVHQ8BAf8EBAMCAQYwEgYD\n\
VR0TAQH/BAgwBgEB/wIBAjAdBgNVHQ4EFgQUJOhTV118NECHqeuU27rhFnj8KaQw\n\
HwYDVR0jBBgwFoAUJOhTV118NECHqeuU27rhFnj8KaQwDQYJKoZIhvcNAQELBQAD\n\
ggEBAHwOf9Ur1l0Ar5vFE6PNrZWrDfQIMyEfdgSKofCdTckbqXNTiXdgbHs+TWoQ\n\
wAB0pfJDAHJDXOTCWRyTeXOseeOi5Btj5CnEuw3P0oXqdqevM1/+uWp0CM35zgZ8\n\
VD4aITxity0djzE6Qnx3Syzz+ZkoBgTnNum7d9A66/V636x4vTeqbZFBr9erJzgz\n\
hhurjcoacvRNhnjtDRM0dPeiCJ50CP3wEYuvUzDHUaowOsnLCjQIkWbR7Ni6KEIk\n\
MOz2U0OBSif3FTkhCgZWQKOOLo1P42jHC3ssUZAtVNXrCk3fw9/E15k8NPkBazZ6\n\
0iykLhH1trywrKRMVw67F44IE8Y=\n\
-----END CERTIFICATE-----\n";

fn decode_pem_certificate(pem: &str) -> anyhow::Result<Vec<u8>> {
    let mut der = Vec::new();
    let mut accumulator = 0u32;
    let mut bits = 0u8;
    let body: String = pem.lines().filter(|line| !line.starts_with("-----")).collect();
    for byte in body.bytes().filter(|byte| byte.is_ascii_alphanumeric() || *byte == b'+' || *byte == b'/') {
        let value = match byte {
            b'A'..=b'Z' => byte - b'A',
            b'a'..=b'z' => byte - b'a' + 26,
            b'0'..=b'9' => byte - b'0' + 52,
            b'+' => 62,
            b'/' => 63,
            _ => unreachable!(),
        } as u32;
        accumulator = (accumulator << 6) | value;
        bits += 6;
        if bits >= 8 {
            bits -= 8;
            der.push(((accumulator >> bits) & 0xff) as u8);
        }
    }
    if der.is_empty() { anyhow::bail!("Cloudflare Origin CA root PEM is empty"); }
    Ok(der)
}

// >>> watchlist-begin (单元测试通过 include! 抽取这一段，保持标记不变)

const WATCHLIST_REWARM_DEFAULT_MINUTE: i64 = 9 * 60 + 13; // 美东 09:13
const WATCHLIST_PIN_RETRY_MS: i64 = 30_000;
const WATCHLIST_PIN_MAX_ATTEMPTS: u32 = 5;

struct WatchlistSettings {
    symbols: Vec<String>,
    routes: BTreeMap<String, String>,
    rewarm_minute: i64,
}

#[derive(Debug, Clone, Deserialize)]
struct WatchlistGroup {
    ip: String,
    symbols: Vec<String>,
}

fn parse_watchlist_groups(raw: &str) -> Vec<WatchlistGroup> {
    if raw.trim().is_empty() || raw.trim() == "[]" { return Vec::new(); }
    let parsed: Vec<WatchlistGroup> = match serde_json::from_str(raw) {
        Ok(groups) => groups,
        Err(error) => {
            eprintln!("[watchlist] invalid REALTIME_WATCHLIST JSON: {error}; watchlist disabled");
            return Vec::new();
        }
    };
    let mut groups_out = Vec::new();
    let mut seen = BTreeSet::new();
    for group in parsed {
        let ip = group.ip.trim().to_string();
        if ip.parse::<std::net::IpAddr>().is_err() {
            eprintln!("[watchlist] ignore invalid target IP {ip:?}");
            continue;
        }
        let mut symbols = Vec::new();
        for symbol in group.symbols {
            let symbol = symbol.trim().to_ascii_uppercase();
            let valid = !symbol.is_empty() && symbol.len() <= 16
                && symbol.chars().all(|c| c.is_ascii_alphanumeric() || c == '.' || c == '-');
            if !valid { eprintln!("[watchlist] ignore invalid symbol {symbol:?}"); continue; }
            if seen.insert(symbol.clone()) { symbols.push(symbol); }
            else { eprintln!("[watchlist] ignore duplicate symbol {symbol}"); }
        }
        if !symbols.is_empty() { groups_out.push(WatchlistGroup { ip, symbols }); }
    }
    groups_out
}

/// "qqq, SPY ,qqq,BRK.B,bad symbol" -> ["QQQ", "SPY", "BRK.B"]（大写、去空格、去重、丢弃非法项）
fn parse_watchlist(raw: &str) -> Vec<String> {
    let mut out: Vec<String> = Vec::new();
    for part in raw.split(',') {
        let symbol = part.trim().to_ascii_uppercase();
        if symbol.is_empty() {
            continue;
        }
        let valid = symbol.len() <= 16
            && symbol
                .chars()
                .all(|c| c.is_ascii_alphanumeric() || c == '.' || c == '-');
        if !valid {
            eprintln!("[watchlist] ignore invalid symbol {symbol:?}");
            continue;
        }
        if !out.contains(&symbol) {
            out.push(symbol);
        }
    }
    out
}

/// "09:13" -> 553（当天第几分钟）；格式不对返回 None。
fn parse_rewarm_minute(raw: &str) -> Option<i64> {
    let (hour, minute) = raw.trim().split_once(':')?;
    let hour: i64 = hour.trim().parse().ok()?;
    let minute: i64 = minute.trim().parse().ok()?;
    if (0..24).contains(&hour) && (0..60).contains(&minute) {
        Some(hour * 60 + minute)
    } else {
        None
    }
}

fn load_watchlist_settings() -> WatchlistSettings {
    let groups = parse_watchlist_groups(&env::var("REALTIME_WATCHLIST").unwrap_or_default());
    let mut symbols = Vec::new();
    let mut routes = BTreeMap::new();
    for group in groups {
        for symbol in group.symbols {
            routes.insert(symbol.clone(), group.ip.clone());
            symbols.push(symbol);
        }
    }
    let mut rewarm_minute = WATCHLIST_REWARM_DEFAULT_MINUTE;
    if let Ok(raw) = env::var("REALTIME_REWARM_ET") {
        if !raw.trim().is_empty() {
            match parse_rewarm_minute(&raw) {
                // 重新暖机必须发生在开盘之前，否则会打断盘中的实时数据
                Some(minute) if minute < RTH_OPEN_MINUTE => rewarm_minute = minute,
                _ => eprintln!("[watchlist] invalid REALTIME_REWARM_ET={raw:?} (need HH:MM before 09:30), using 09:13"),
            }
        }
    }
    WatchlistSettings { symbols, routes, rewarm_minute }
}

fn et_date_of_ms(ms: i64) -> Option<NaiveDate> {
    Some(DateTime::<Utc>::from_timestamp_millis(ms)?.with_timezone(&New_York).date_naive())
}

/// 现在是否该做“每日重新暖机”：周一到周五、美东时刻在 [rewarm_minute, 09:30) 之内、且今天还没做过。
/// 到点则返回今天的美东日期，调用方据此记下“今天已做”。
fn watchlist_rewarm_due(now_ms: i64, rewarm_minute: i64, done_for: Option<NaiveDate>) -> Option<NaiveDate> {
    let et = DateTime::<Utc>::from_timestamp_millis(now_ms)?.with_timezone(&New_York);
    if matches!(et.weekday(), Weekday::Sat | Weekday::Sun) {
        return None;
    }
    let minute = i64::from(et.hour()) * 60 + i64::from(et.minute());
    let today = et.date_naive();
    if done_for == Some(today) || minute < rewarm_minute || minute >= RTH_OPEN_MINUTE {
        return None;
    }
    Some(today)
}

// <<< watchlist-end

/// 把一个 symbol 固定下来：没有状态就暖机、占用 WS 名额、挂占位订阅者、请求订阅 WS。
/// Ok(true) = 已固定；Ok(false) = 名额不足（不再重试）；Err = 暖机失败（调用方可重试）。
async fn pin_symbol(
    config: &Config,
    symbols: &mut HashMap<String, SymbolState>,
    ws_slots: &mut WsSlots,
    sub_tx: &mpsc::UnboundedSender<SubCmd>,
    symbol: &str,
    phantom_id: u64,
) -> anyhow::Result<bool> {
    if config.use_tv_ws {
        let created = !symbols.contains_key(symbol);
        if created { symbols.insert(symbol.to_string(), warm_up(config, symbol).await?); }
        if let Some(state) = symbols.get_mut(symbol) {
            state.analyzer_enabled = true;
            // Keep the pinned subscriber alive while discarding its broadcasts.
            let (sink, mut receiver) = mpsc::unbounded_channel::<String>();
            tokio::spawn(async move { while receiver.recv().await.is_some() {} });
            state.subscribers.insert(phantom_id, sink);
            state.idle_since_ms = None;
        }
        let _ = sub_tx.send(SubCmd::Add(symbol.to_string()));
        return Ok(true);
    }
    let created = !symbols.contains_key(symbol);
    if created {
        let state = warm_up(config, symbol).await?;
        symbols.insert(symbol.to_string(), state);
    }
    let decision = ws_slots.request(symbol, |held| {
        symbols.get(held).map_or(false, |state| !state.subscribers.is_empty())
    });
    match decision {
        SlotDecision::Held | SlotDecision::Granted => {}
        SlotDecision::GrantedAfterEvicting(victim) => {
            println!(
                "[watchlist] ws slots full ({}), evict idle symbol={victim} for pinned symbol={symbol}",
                config.max_ws_symbols
            );
            let _ = sub_tx.send(SubCmd::Remove(victim.clone()));
            symbols.remove(&victim);
        }
        SlotDecision::Full => {
            eprintln!(
                "[watchlist] WARN: no free ws slot for symbol={symbol} (max {}), not pinned",
                config.max_ws_symbols
            );
            if created {
                symbols.remove(symbol);
            }
            return Ok(false);
        }
    }
    if let Some(state) = symbols.get_mut(symbol) {
        state.analyzer_enabled = true;
        // 占位订阅者：接收端一直在，只是把收到的内容丢掉；这样 broadcast 不会把它当成断开的订阅者清掉。
        let (tx, mut rx) = mpsc::unbounded_channel::<String>();
        tokio::spawn(async move { while rx.recv().await.is_some() {} });
        state.subscribers.insert(phantom_id, tx);
        state.idle_since_ms = None;
    }
    let _ = sub_tx.send(SubCmd::Add(symbol.to_string())); // 重复订阅同一个 symbol 是幂等的
    Ok(true)
}

/// 每日开盘前重新暖机：丢掉旧状态，从数据库重新加载；WS 订阅不动，浏览器和占位订阅者原样转移到新状态上。
/// 暖机失败就保留旧状态。每只之间留一点间隔，避免 REST 请求挤在一起。
async fn rewarm_pinned(config: &Config, symbols: &mut HashMap<String, SymbolState>, pinned: &[String]) {
    for symbol in pinned {
        if !symbols.contains_key(symbol) {
            continue;
        }
        match warm_up(config, symbol).await {
            Ok(mut fresh) => {
                if let Some(old) = symbols.remove(symbol) {
                    fresh.subscribers = old.subscribers;
                    fresh.analyzer_enabled = old.analyzer_enabled;
                }
                fresh.idle_since_ms = None;
                symbols.insert(symbol.clone(), fresh);
                println!("[watchlist] re-warmed symbol={symbol}");
            }
            Err(error) => {
                eprintln!("[watchlist] re-warm failed symbol={symbol}: {error:#} (keeping the old state)");
            }
        }
        tokio::time::sleep(Duration::from_millis(1500)).await;
    }
}

// ---------------------------------------------------------------------------
// 引擎 Actor（ChanEngine 含 Rc/RefCell，必须固定在单线程上）
// ---------------------------------------------------------------------------

async fn actor_main(
    mut cmd_rx: mpsc::UnboundedReceiver<Cmd>,
    sub_tx: mpsc::UnboundedSender<SubCmd>,
    config: Arc<Config>,
) {
    let mut symbols: HashMap<String, SymbolState> = HashMap::new();
    // Browser-only non-3m states are isolated from pinned watchlist states.
    let mut browser_states: HashMap<(String, String), SymbolState> = HashMap::new();
    let mut subscriber_symbol: HashMap<u64, String> = HashMap::new();
    let mut browser_subscriber_key: HashMap<u64, (String, String)> = HashMap::new();
    let mut ws_slots = WsSlots::new(config.max_ws_symbols);
    let mut ticker = tokio::time::interval(Duration::from_secs(1));
    ticker.set_missed_tick_behavior(MissedTickBehavior::Delay);

    // --- 关注列表（固定订阅）---
    let watch = load_watchlist_settings();
    let mut pin_queue: std::collections::VecDeque<(String, u32, i64)> =
        watch.symbols.iter().map(|symbol| (symbol.clone(), 0u32, 0i64)).collect();
    let mut pinned_symbols: Vec<String> = Vec::new();
    let mut phantom_next: u64 = u64::MAX; // 占位订阅者的 id 从最大值往下取，不会和浏览器的 id 冲突
    let mut rewarm_done_for: Option<NaiveDate> = None;
    {
        let now_ms = Utc::now().timestamp_millis();
        // 启动时已经晚于重新暖机时刻：固定股票刚从数据库暖机，今天就不用再重复一次
        if matches!(et_minute_of_day(now_ms), Some(minute) if minute >= watch.rewarm_minute) {
            rewarm_done_for = et_date_of_ms(now_ms);
        }
        if watch.symbols.is_empty() {
            println!("[watchlist] disabled (REALTIME_WATCHLIST not set)");
        } else {
            println!("[watchlist] symbols={:?} re-warm daily at {:02}:{:02} ET", watch.symbols, watch.rewarm_minute / 60, watch.rewarm_minute % 60);
            if !config.use_tv_ws && watch.symbols.len() >= config.max_ws_symbols {
                eprintln!("[watchlist] WARN: the watchlist uses all ws slots; browsing other symbols will have no realtime");
            }
        }
    }

    loop {
        tokio::select! {
            command = cmd_rx.recv() => {
                let Some(command) = command else { break };
                match command {
                    Cmd::Subscribe { id, symbol, resolution, sink } => {
                        if resolution != "3" {
                            let key = (symbol.clone(), resolution.clone());
                            if !browser_states.contains_key(&key) {
                                match warm_up_browser_resolution(&config, &symbol, &resolution).await {
                                    Ok(state) => { browser_states.insert(key.clone(), state); }
                                    Err(error) => {
                                        eprintln!("[realtime] browser warmup failed symbol={symbol} resolution={resolution}: {error:#}");
                                        let _ = sink.send(error_payload(&format!("warmup failed: {error:#}")));
                                        continue;
                                    }
                                }
                            }
                            if let Some(state) = browser_states.get_mut(&key) {
                                let first_subscriber = state.subscribers.is_empty();
                                state.subscribers.insert(id, sink.clone());
                                state.idle_since_ms = None;
                                browser_subscriber_key.insert(id, key.clone());
                                if first_subscriber {
                                    let _ = sub_tx.send(SubCmd::AddResolution { symbol: symbol.clone(), resolution: resolution.clone() });
                                }
                                if let Ok(payload) = serde_json::to_string(&make_result(state, &resolution)) {
                                    let _ = sink.send(payload);
                                }
                            }
                            continue;
                        }
                        if !symbols.contains_key(&symbol) {
                            match warm_up(&config, &symbol).await {
                                Ok(state) => {
                                    symbols.insert(symbol.clone(), state);
                                }
                                Err(error) => {
                                    eprintln!("[realtime] warmup failed symbol={symbol}: {error:#}");
                                    let _ = sink.send(error_payload(&format!("warmup failed: {error:#}")));
                                    continue;
                                }
                            }
                        }
                        // TwelveData WS 名额（LRU）：该 symbol 第一次有人看时才需要申请。
                        // 名额已满则先取消订阅“最久没人看”的 symbol 并释放其状态，再订阅新的。
                        if !config.use_tv_ws && symbols.get(&symbol).map_or(false, |state| state.subscribers.is_empty()) {
                            let decision = ws_slots.request(&symbol, |held| {
                                symbols.get(held).map_or(false, |state| !state.subscribers.is_empty())
                            });
                            match decision {
                                SlotDecision::Held | SlotDecision::Granted => {}
                                SlotDecision::GrantedAfterEvicting(victim) => {
                                    println!(
                                        "[realtime] ws slots full ({}), evict idle symbol={victim} for symbol={symbol}",
                                        config.max_ws_symbols
                                    );
                                    let _ = sub_tx.send(SubCmd::Remove(victim.clone()));
                                    symbols.remove(&victim);
                                }
                                SlotDecision::Full => {
                                    eprintln!(
                                        "[realtime] WARN: ws slots full ({}) and all in use; symbol={symbol} is snapshot-only (no realtime ticks)",
                                        config.max_ws_symbols
                                    );
                                    // 只发一次历史快照，不订阅、不登记订阅者，也不保留状态（下次再看会重新暖机）。
                                    if let Some(state) = symbols.get(&symbol) {
                                        if let Ok(payload) = serde_json::to_string(&make_result(state, "3m")) {
                                            let _ = sink.send(payload);
                                        }
                                    }
                                    symbols.remove(&symbol);
                                    continue;
                                }
                            }
                        }
                        let Some(state) = symbols.get_mut(&symbol) else { continue };
                        let first_subscriber = state.subscribers.is_empty();
                        state.subscribers.insert(id, sink.clone());
                        state.idle_since_ms = None;
                        subscriber_symbol.insert(id, symbol.clone());
                        if first_subscriber {
                            let _ = sub_tx.send(SubCmd::Add(symbol.clone()));
                        }
                        if let Ok(payload) = serde_json::to_string(&make_result(state, "3m")) {
                            let _ = sink.send(payload);
                        }
                        println!(
                            "[realtime] subscriber added id={id} symbol={symbol} subscribers={}",
                            state.subscribers.len()
                        );
                    }
                    Cmd::Unsubscribe { id } => {
                        if let Some((symbol, resolution)) = browser_subscriber_key.remove(&id) {
                            let key = (symbol.clone(), resolution.clone());
                            if let Some(state) = browser_states.get_mut(&key) {
                                state.subscribers.remove(&id);
                                if state.subscribers.is_empty() {
                                    state.idle_since_ms = Some(Utc::now().timestamp_millis());
                                    let _ = sub_tx.send(SubCmd::RemoveResolution { symbol, resolution });
                                }
                            }
                            continue;
                        }
                        if let Some(symbol) = subscriber_symbol.remove(&id) {
                            if let Some(state) = symbols.get_mut(&symbol) {
                                state.subscribers.remove(&id);
                                // 浏览器离开时不立刻取消 TwelveData 订阅（避免来回切换时重复暖机）；
                                // 只记录“最近使用”，名额满时才按 LRU 踢掉最久没人看的 symbol。
                                if !config.use_tv_ws { ws_slots.touch(&symbol); }
                                if state.subscribers.is_empty() {
                                    state.idle_since_ms = Some(Utc::now().timestamp_millis());
                                }
                                println!(
                                    "[realtime] subscriber removed id={id} symbol={symbol} subscribers={}",
                                    state.subscribers.len()
                                );
                            }
                        }
                    }
                    Cmd::Tick { symbol, price, ts_ms } => {
                        debug_log!(
                            "[realtime] actor received tick symbol={} price={} ts_ms={}",
                            symbol, price, ts_ms
                        );
                        if let Some(state) = symbols.get_mut(&symbol) {
                            let mut changed = state.on_tick(price, ts_ms);
                            if state.needs_backfill(Utc::now().timestamp_millis()) {
                                changed |= backfill_cycle(&config, state, false).await > 0;
                            }
                            if changed {
                                debug_log!("[realtime] new bar(s) committed, broadcasting symbol={}", symbol);
                                broadcast(state);
                            }
                        }
                    }
                    Cmd::TvBar { symbol, resolution, bar } => {
                        if resolution == "3" {
                          if let Some(state) = symbols.get_mut(&symbol) {
                            let mut changed = state.on_tv_bar(bar);
                            if state.needs_backfill(Utc::now().timestamp_millis()) {
                                changed |= backfill_cycle(&config, state, false).await > 0;
                            }
                            if changed { broadcast(state); }
                          }
                        } else if let Some(state) = browser_states.get_mut(&(symbol.clone(), resolution.clone())) {
                            let changed = state.on_tv_bar(bar);
                            if changed { broadcast_without_analyzer(state, &resolution); }
                        }
                    }
                    Cmd::Resync => {
                        // Preserve TwelveData's existing reconnect reconciliation behavior.
                        for state in symbols.values_mut() {
                            state.backfill_attempts = 0;
                            if backfill_cycle(&config, state, true).await > 0 {
                                broadcast(state);
                            }
                        }
                    }
                    Cmd::TvResync(symbols_to_sync) => {
                        for symbol in &symbols_to_sync {
                            if let Some(state) = symbols.get_mut(symbol) {
                                state.backfill_attempts = 0;
                                if backfill_cycle(&config, state, true).await > 0 {
                                    broadcast(state);
                                }
                            }
                        }
                        for ((symbol, resolution), state) in browser_states.iter_mut() {
                            if symbols_to_sync.iter().any(|item| item == symbol) {
                                // TV WS history is replayed after reconnect; the state rejects duplicates.
                                state.backfill_attempts = 0;
                                let _ = resolution;
                            }
                        }
                    }
                }
            }
            _ = ticker.tick() => {
                let now_ms = Utc::now().timestamp_millis();
                for state in symbols.values_mut() {
                    let mut changed = if config.use_tv_ws {
                        false
                    } else {
                        state.flush_stale(now_ms)
                    };
                    if state.needs_backfill(now_ms) {
                        changed |= backfill_cycle(&config, state, false).await > 0;
                    }
                    if changed {
                        broadcast(state);
                    }
                }
                for ((symbol, resolution), state) in browser_states.iter_mut() {
                    if state.needs_backfill(now_ms) {
                        let changed = backfill_browser_state(&config, state, resolution).await > 0;
                        if changed { broadcast_without_analyzer(state, resolution); }
                    }
                    let _ = symbol;
                }
                let expired_browser: Vec<(String, String)> = browser_states.iter()
                    .filter(|(_, state)| idle_expired(state.idle_since_ms, state.subscribers.len(), now_ms, config.idle_unsubscribe_ms))
                    .map(|(key, _)| key.clone()).collect();
                for (symbol, resolution) in expired_browser {
                    let _ = sub_tx.send(SubCmd::RemoveResolution { symbol: symbol.clone(), resolution: resolution.clone() });
                    browser_states.remove(&(symbol, resolution));
                }
                // 空闲超时：最后一个浏览器离开超过 REALTIME_IDLE_MINUTES 后，取消订阅并释放状态。
                let expired: Vec<String> = symbols
                    .iter()
                    .filter(|(_, state)| {
                        idle_expired(state.idle_since_ms, state.subscribers.len(), now_ms, config.idle_unsubscribe_ms)
                    })
                    .map(|(symbol, _)| symbol.clone())
                    .collect();
                for symbol in expired {
                    println!(
                        "[realtime] idle for {} min, unsubscribe and release symbol={symbol}",
                        config.idle_unsubscribe_ms / 60_000
                    );
                    let _ = sub_tx.send(SubCmd::Remove(symbol.clone()));
                    if !config.use_tv_ws { ws_slots.remove(&symbol); }
                    pinned_symbols.retain(|pinned| pinned != &symbol);
                    symbols.remove(&symbol);
                }

                // 关注列表：每秒最多处理一只（自然错开暖机时的 REST 请求）；失败最多重试几次
                if let Some((symbol, attempts, not_before_ms)) = pin_queue.front().cloned() {
                    if now_ms >= not_before_ms {
                        pin_queue.pop_front();
                        match pin_symbol(&config, &mut symbols, &mut ws_slots, &sub_tx, &symbol, phantom_next).await {
                            Ok(true) => {
                                phantom_next -= 1;
                                pinned_symbols.push(symbol.clone());
                                println!(
                                    "[watchlist] pinned symbol={symbol} ({}/{} ws slots in use)",
                                    ws_slots.order.len(),
                                    config.max_ws_symbols
                                );
                            }
                            Ok(false) => {}
                            Err(error) => {
                                eprintln!("[watchlist] pin failed symbol={symbol} attempt={}: {error:#}", attempts + 1);
                                if attempts + 1 < WATCHLIST_PIN_MAX_ATTEMPTS {
                                    pin_queue.push_back((symbol, attempts + 1, now_ms + WATCHLIST_PIN_RETRY_MS));
                                }
                            }
                        }
                    }
                }
                // 关注列表：每个交易日开盘前重新暖机一次
                if !pinned_symbols.is_empty() {
                    if let Some(today) = watchlist_rewarm_due(now_ms, watch.rewarm_minute, rewarm_done_for) {
                        rewarm_done_for = Some(today);
                        println!("[watchlist] daily re-warm start ({} symbols)", pinned_symbols.len());
                        rewarm_pinned(&config, &mut symbols, &pinned_symbols).await;
                    }
                }
            }
            else => break,
        }
    }
}

// ---------------------------------------------------------------------------
// TwelveData 共享 WebSocket（tick fan-out）
// ---------------------------------------------------------------------------

async fn twelvedata_supervisor(
    api_key: String,
    cmd_tx: mpsc::UnboundedSender<Cmd>,
    mut sub_rx: mpsc::UnboundedReceiver<SubCmd>,
) {
    if api_key.is_empty() {
        eprintln!("[twelvedata] TWELVEDATA_APIKEY is not set; realtime ticks are disabled");
        return;
    }

    let url = format!("{TWELVEDATA_WS}?apikey={api_key}");
    let mut desired: BTreeSet<String> = BTreeSet::new();
    let mut backoff_secs = 1u64;

    loop {
        eprintln!("[twelvedata] connecting");
        let (socket, _) = match connect_async(url.as_str()).await {
            Ok(pair) => pair,
            Err(error) => {
                eprintln!("[twelvedata] connect failed: {error}");
                tokio::time::sleep(Duration::from_secs(backoff_secs)).await;
                backoff_secs = (backoff_secs * 2).min(30);
                continue;
            }
        };
        eprintln!("[twelvedata] connected");
        backoff_secs = 1;
        // 每次（重）连都让 actor 用 REST 对账一次；首次连接时还没有 symbol，是空操作。
        let _ = cmd_tx.send(Cmd::Resync);

        let (mut sink, mut stream) = socket.split();

        // TwelveData basic plan 只允许同时订阅 1 个 symbol，串行订阅。
        // 用 channel 传递订阅指令，确保一次只发一个。
        let (subscribe_tx, mut subscribe_rx) = mpsc::unbounded_channel::<String>();

        // 先把当前 desired 里的 symbol 加入订阅队列
        for symbol in &desired {
            let _ = subscribe_tx.send(symbol.clone());
        }

        let mut current_subscribed: Option<String> = None;
        let mut heartbeat = tokio::time::interval(Duration::from_secs(10));
        heartbeat.set_missed_tick_behavior(MissedTickBehavior::Delay);

        // 用于在 handle_twelvedata_text 中通知主循环发下一个
        let mut next_subscribe = NextSubscribe {
            state: NextSubscribeState::None,
            pending: Vec::new(),
        };

        loop {
            tokio::select! {
                // 发送待订阅的 symbol（如果有）
                maybe_symbol = subscribe_rx.recv() => {
                    if let Some(symbol) = maybe_symbol {
                        send_subscribe(&mut sink, &symbol).await;
                        current_subscribed = Some(symbol);
                        next_subscribe.state = NextSubscribeState::None;
                    }
                },
                command = sub_rx.recv() => match command {
                    Some(SubCmd::Add(symbol)) => {
                        if desired.insert(symbol.clone()) {
                            // 新增的 symbol 加入订阅队列
                            let _ = subscribe_tx.send(symbol.clone());
                        }
                    }
                    Some(SubCmd::Remove(symbol)) => {
                        if desired.remove(&symbol) {
                            if current_subscribed.as_ref() == Some(&symbol) {
                                current_subscribed = None;
                                // 取消当前订阅后，不自动发下一个，等队列里的
                            } else {
                                // 取消的不是当前正在订阅的，从队列移除（简单跳过，下次处理）
                            }
                            send_unsubscribe(&mut sink, &symbol).await;
                        }
                    }
                    Some(SubCmd::AddResolution { .. }) | Some(SubCmd::RemoveResolution { .. }) => {
                        // The legacy TwelveData path only emits 3m ticks. Non-3m
                        // browser subscriptions are served by the TradingView WS path.
                    }
                    None => return,
                },
                message = stream.next() => match message {
                    Some(Ok(ClientMessage::Text(text))) => {
                        handle_twelvedata_text(&text, &cmd_tx, &mut current_subscribed, &mut next_subscribe);
                        // 根据订阅状态发送下一个
                        match next_subscribe.state {
                            NextSubscribeState::Failed | NextSubscribeState::Success => {
                                if let Some(symbol) = next_subscribe.pending.first() {
                                    if let Err(error) = sink.send(ClientMessage::Text(json!({ "action": "subscribe", "params": { "symbols": [symbol] } }).to_string().into())).await {
                                        eprintln!("[twelvedata] send subscribe failed: {error:?}");
                                    } else {
                                        println!("[twelvedata] sent subscribe for {symbol}");
                                    }
                                }
                                next_subscribe.state = NextSubscribeState::None;
                            }
                            NextSubscribeState::None => {}
                        }
                    }
                    Some(Ok(ClientMessage::Ping(payload))) => {
                        let _ = sink.send(ClientMessage::Pong(payload)).await;
                    }
                    Some(Ok(ClientMessage::Close(frame))) => {
                        eprintln!("[twelvedata] server closed connection: {frame:?}");
                        break;
                    }
                    Some(Ok(_)) => {}
                    Some(Err(error)) => {
                        eprintln!("[twelvedata] stream error: {error}");
                        break;
                    }
                    None => {
                        eprintln!("[twelvedata] stream ended");
                        break;
                    }
                },
                _ = heartbeat.tick() => {
                    let payload = json!({ "action": "heartbeat" }).to_string();
                    let _ = sink.send(ClientMessage::Text(payload.into())).await;
                }
            }

            // 处理订阅状态后的操作
            if let NextSubscribeState::Failed = next_subscribe.state {
                // 订阅失败，发队列中的下一个
                next_subscribe.state = NextSubscribeState::None;
                loop {
                    match subscribe_rx.try_recv() {
                        Ok(symbol) => {
                            let _ = subscribe_tx.send(symbol);
                            break;
                        }
                        Err(mpsc::error::TryRecvError::Empty) => break,
                        Err(mpsc::error::TryRecvError::Disconnected) => return,
                    }
                }
            } else if let NextSubscribeState::Success = next_subscribe.state {
                // 订阅成功，发队列中的下一个
                next_subscribe.state = NextSubscribeState::None;
                loop {
                    match subscribe_rx.try_recv() {
                        Ok(symbol) => {
                            let _ = subscribe_tx.send(symbol);
                            break;
                        }
                        Err(mpsc::error::TryRecvError::Empty) => break,
                        Err(mpsc::error::TryRecvError::Disconnected) => return,
                    }
                }
            }
        }

        eprintln!("[twelvedata] disconnected; reconnecting in 2s");
        tokio::time::sleep(Duration::from_secs(2)).await;
        // 重连后按 `desired` 重新订阅。
    }
}

async fn tv_ws_supervisor(
    url: String,
    token: String,
    target_ip: Option<String>,
    cmd_tx: mpsc::UnboundedSender<Cmd>,
    mut sub_rx: mpsc::UnboundedReceiver<SubCmd>,
) {
    let mut desired = BTreeSet::<(String, String)>::new();
    let mut backoff = 1u64;
    let target_tls_config = if target_ip.is_some() {
        let mut roots = rustls::RootCertStore::from_iter(webpki_roots::TLS_SERVER_ROOTS.iter().cloned());
        let root_der = match decode_pem_certificate(CLOUDFLARE_ORIGIN_CA_ROOT_PEM) {
            Ok(der) => der,
            Err(error) => {
                eprintln!("[tv-ws] failed to decode bundled Cloudflare Origin CA root: {error:#}");
                return;
            }
        };
        if let Err(error) = roots.add(rustls::pki_types::CertificateDer::from(root_der)) {
            eprintln!("[tv-ws] failed to add bundled Cloudflare Origin CA root: {error}");
            return;
        }
        Some(Arc::new(
            rustls::ClientConfig::builder()
                .with_root_certificates(roots)
                .with_no_client_auth(),
        ))
    } else {
        None
    };
    loop {
        let endpoint = match reqwest::Url::parse(&url) {
            Ok(mut parsed) => {
                if !token.is_empty() && parsed.query_pairs().all(|(key, _)| key != "token") { parsed.query_pairs_mut().append_pair("token", &token); }
                parsed
            }
            Err(error) => { eprintln!("[tv-ws] invalid URL: {error}"); return; }
        };
        let connection = if let Some(ip) = target_ip.as_deref() {
            let port = endpoint.port_or_known_default().unwrap_or(443);
            match ip.parse::<std::net::IpAddr>() {
                Ok(ip_addr) => match TcpStream::connect(SocketAddr::new(ip_addr, port)).await {
                    Ok(stream) => client_async_tls_with_config(
                        endpoint.as_str(),
                        stream,
                        None,
                        target_tls_config.as_ref().map(|config| Connector::Rustls(Arc::clone(config))),
                    )
                        .await.map_err(|error| error.to_string()),
                    Err(error) => Err(error.to_string()),
                },
                Err(error) => Err(error.to_string()),
            }
        } else {
            connect_async(endpoint.as_str()).await.map_err(|error| error.to_string())
        };
        let (socket, _) = match connection {
            Ok(pair) => pair,
            Err(error) => {
                eprintln!("[tv-ws] connect failed target_ip={:?}: {error}", target_ip);
                // Keep consuming subscription changes while disconnected so a
                // symbol added during backoff is included on the next connect.
                tokio::select! {
                    _ = tokio::time::sleep(Duration::from_secs(backoff)) => {}
                    command = sub_rx.recv() => match command {
                        Some(SubCmd::Add(symbol)) => { desired.insert((symbol, "3".to_string())); }
                        Some(SubCmd::Remove(symbol)) => { desired.remove(&(symbol, "3".to_string())); }
                        Some(SubCmd::AddResolution { symbol, resolution }) => { desired.insert((symbol, resolution)); }
                        Some(SubCmd::RemoveResolution { symbol, resolution }) => { desired.remove(&(symbol, resolution)); }
                        None => return,
                    }
                }
                backoff = (backoff * 2).min(30);
                continue;
            }
        };
        eprintln!("[tv-ws] connected");
        backoff = 1;
        let resync_symbols: Vec<String> = desired.iter().filter(|(_, resolution)| resolution == "3").map(|(symbol, _)| symbol.clone()).collect();
        let _ = cmd_tx.send(Cmd::TvResync(resync_symbols));
        let (mut sink, mut stream) = socket.split();
        let mut subscribed = BTreeSet::<(String, String)>::new();
        let mut last_resync_ms = BTreeMap::<(String, String), i64>::new();
        let mut heartbeat = tokio::time::interval(Duration::from_secs(20));
        heartbeat.set_missed_tick_behavior(MissedTickBehavior::Delay);
        heartbeat.tick().await;
        for (symbol, resolution) in &desired {
            let msg = json!({"action":"subscribe","symbol":symbol,"resolution":resolution,"count":2000});
            if sink.send(ClientMessage::Text(msg.to_string().into())).await.is_ok() { subscribed.insert((symbol.clone(), resolution.clone())); }
        }
        let mut failed = false;
        loop {
            tokio::select! {
                command = sub_rx.recv() => match command {
                    Some(command @ SubCmd::Add(_)) | Some(command @ SubCmd::AddResolution { .. }) => {
                        let (symbol, resolution) = match command {
                            SubCmd::Add(symbol) => (symbol, "3".to_string()),
                            SubCmd::AddResolution { symbol, resolution } => (symbol, resolution),
                            _ => unreachable!(),
                        };
                        let key = (symbol.clone(), resolution.clone());
                        desired.insert(key.clone());
                        if subscribed.insert(key) {
                            let msg = json!({"action":"subscribe","symbol":symbol,"resolution":resolution,"count":2000});
                            if let Err(error) = sink.send(ClientMessage::Text(msg.to_string().into())).await {
                                eprintln!("[tv-ws] subscribe send failed: {error}"); failed = true; break;
                            }
                        }
                    }
                    Some(command @ SubCmd::Remove(_)) | Some(command @ SubCmd::RemoveResolution { .. }) => {
                        let (symbol, resolution) = match command {
                            SubCmd::Remove(symbol) => (symbol, "3".to_string()),
                            SubCmd::RemoveResolution { symbol, resolution } => (symbol, resolution),
                            _ => unreachable!(),
                        };
                        desired.remove(&(symbol.clone(), resolution.clone()));
                        subscribed.remove(&(symbol.clone(), resolution.clone()));
                        let msg = json!({"action":"unsubscribe","symbol":symbol,"resolution":resolution});
                        let _ = sink.send(ClientMessage::Text(msg.to_string().into())).await;
                    }
                    None => return,
                },
                incoming = stream.next() => match incoming {
                    Some(Ok(ClientMessage::Text(text))) => {
                        let Ok(msg) = serde_json::from_str::<Value>(&text) else { continue };
                        match msg.get("type").and_then(Value::as_str) {
                            Some("history") => {
                                let Some(symbol) = msg.get("symbol").and_then(Value::as_str).map(normalize_symbol) else { continue };
                                let resolution = msg.get("resolution").and_then(Value::as_str).map(normalize_resolution).unwrap_or_else(|| "3".to_string());
                                let Some(rows) = msg.get("bars").and_then(Value::as_array) else { continue };
                                for row in rows {
                                    let Some(time) = row.get("time").and_then(Value::as_i64) else { continue };
                                    let (Some(open), Some(high), Some(low), Some(close)) = (json_f64(row.get("open")), json_f64(row.get("high")), json_f64(row.get("low")), json_f64(row.get("close"))) else { continue };
                                    let _ = cmd_tx.send(Cmd::TvBar { symbol: symbol.clone(), resolution: resolution.clone(), bar: Bar {
                                        time_ms: time,
                                        open, high, low, close,
                                        volume: json_f64(row.get("volume")).unwrap_or(0.0),
                                    }});
                                }
                            }
                            Some("bar") => {
                                let Some(symbol) = msg.get("symbol").and_then(Value::as_str).map(normalize_symbol) else { continue };
                                let resolution = msg.get("resolution").and_then(Value::as_str).map(normalize_resolution).unwrap_or_else(|| "3".to_string());
                                let Some(row) = msg.get("bar") else { continue };
                                let Some(time_ms) = row.get("time").and_then(Value::as_i64) else { continue };
                                let (Some(open), Some(high), Some(low), Some(close)) = (json_f64(row.get("open")), json_f64(row.get("high")), json_f64(row.get("low")), json_f64(row.get("close"))) else { continue };
                                let bar = Bar { time_ms, open, high, low, close, volume: json_f64(row.get("volume")).unwrap_or(0.0) };
                                let _ = cmd_tx.send(Cmd::TvBar { symbol, resolution, bar });
                            }
                            Some("status") if msg.get("status").and_then(Value::as_str) == Some("reconnecting") => {
                                let symbol = msg.get("symbol").and_then(Value::as_str).map(normalize_symbol);
                                let resolution = msg.get("resolution").and_then(Value::as_str).map(normalize_resolution).unwrap_or_else(|| "3".to_string());
                                let now_ms = Utc::now().timestamp_millis();
                                if let Some(symbol) = symbol {
                                    let key = (symbol.clone(), resolution);
                                    let should_sync = last_resync_ms.get(&key).map_or(true, |last| now_ms - last >= 60_000);
                                    if should_sync {
                                        last_resync_ms.insert(key, now_ms);
                                        let _ = cmd_tx.send(Cmd::TvResync(vec![symbol]));
                                    }
                                } else {
                                    let symbols: Vec<String> = desired.iter().map(|(symbol, _)| symbol.clone()).collect();
                                    if !symbols.is_empty() { let _ = cmd_tx.send(Cmd::TvResync(symbols)); }
                                }
                            }
                            Some("error") => eprintln!("[tv-ws] server error: {text}"),
                            Some("pong") => {}
                            _ => {}
                        }
                    }
                    Some(Ok(ClientMessage::Ping(payload))) => { let _ = sink.send(ClientMessage::Pong(payload)).await; }
                    Some(Ok(ClientMessage::Close(_))) | None => { failed = true; break; }
                    Some(Ok(_)) => {}
                    Some(Err(error)) => { eprintln!("[tv-ws] receive failed: {error}"); failed = true; break; }
                },
                _ = heartbeat.tick() => {
                    let payload = json!({"action":"ping"}).to_string();
                    if let Err(error) = sink.send(ClientMessage::Text(payload.into())).await {
                        eprintln!("[tv-ws] ping failed: {error}"); failed = true; break;
                    }
                }
            }
        }
        if failed {
            eprintln!("[tv-ws] target_ip={:?} disconnected; reconnecting in 2s", target_ip);
            tokio::time::sleep(Duration::from_secs(2)).await;
        }
    }
}

/// 将 actor 的订阅命令按 REALTIME_WATCHLIST 中的 symbol→IP 映射分发到独立连接。
/// 未列入固定映射的普通订阅仍使用 TV_WS_URL 的默认 DNS 连接。
async fn tv_ws_router(
    url: String,
    token: String,
    cmd_tx: mpsc::UnboundedSender<Cmd>,
    mut sub_rx: mpsc::UnboundedReceiver<SubCmd>,
) {
    let settings = load_watchlist_settings();
    let routes = settings.routes;
    let mut senders = BTreeMap::<String, mpsc::UnboundedSender<SubCmd>>::new();

    let (default_tx, default_rx) = mpsc::unbounded_channel();
    tokio::spawn(tv_ws_supervisor(url.clone(), token.clone(), None, cmd_tx.clone(), default_rx));
    senders.insert(String::new(), default_tx);

    let target_ips: BTreeSet<String> = routes.values().cloned().collect();
    for ip in target_ips {
        let (tx, rx) = mpsc::unbounded_channel();
        tokio::spawn(tv_ws_supervisor(url.clone(), token.clone(), Some(ip.clone()), cmd_tx.clone(), rx));
        senders.insert(ip, tx);
    }

    while let Some(command) = sub_rx.recv().await {
        let symbol = match &command {
            SubCmd::Add(symbol) | SubCmd::Remove(symbol) => symbol,
            SubCmd::AddResolution { symbol, .. } | SubCmd::RemoveResolution { symbol, .. } => symbol,
        };
        let key = routes.get(symbol).cloned().unwrap_or_default();
        if let Some(sender) = senders.get(&key) {
            let _ = sender.send(command);
        }
    }
}

async fn send_subscribe<S>(sink: &mut S, symbol: &str)
where
    S: futures_util::Sink<ClientMessage> + Unpin,
    <S as futures_util::Sink<ClientMessage>>::Error: std::fmt::Debug,
{
    let payload = json!({"action":"subscribe","params":{"symbols":symbol}}).to_string();
    eprintln!("[twelvedata] sending subscribe: {}", payload);
    if let Err(error) = sink.send(ClientMessage::Text(payload.into())).await {
        eprintln!("[twelvedata] subscribe send failed symbol={symbol}: {error:?}");
    } else {
        println!("[twelvedata] subscribed symbol={symbol}");
    }
}

async fn send_unsubscribe<S>(sink: &mut S, symbol: &str)
where
    S: futures_util::Sink<ClientMessage> + Unpin,
    <S as futures_util::Sink<ClientMessage>>::Error: std::fmt::Debug,
{
    let payload = json!({"action":"unsubscribe","params":{"symbols":symbol}}).to_string();
    if let Err(error) = sink.send(ClientMessage::Text(payload.into())).await {
        eprintln!("[twelvedata] unsubscribe send failed symbol={symbol}: {error:?}");
    } else {
        println!("[twelvedata] unsubscribed symbol={symbol}");
    }
}

fn handle_twelvedata_text(
    text: &str,
    cmd_tx: &mpsc::UnboundedSender<Cmd>,
    current_subscribed: &mut Option<String>,
    next_subscribe: &mut NextSubscribe,
) {
    debug_log!("[twelvedata] raw message: {}", text);
    let Ok(payload) = serde_json::from_str::<Value>(text) else {
        eprintln!("[twelvedata] failed to parse JSON: {text}");
        return;
    };
    
    debug_log!("[twelvedata] parsed event: {:?}", payload.get("event"));
    
    match payload.get("event").and_then(Value::as_str) {
        Some("price") | Some("quote") => {
            // TwelveData basic plan 可能发送 quote 而不是 price
            let event_name = payload.get("event").and_then(Value::as_str).unwrap_or("unknown");
            let Some(symbol) = payload.get("symbol").and_then(Value::as_str) else {
                eprintln!("[twelvedata] {event_name} event missing symbol: {text}");
                return;
            };
            // 尝试不同的字段名：price 或 ask_price/ask_price（quote）
            let price = if event_name == "price" {
                json_f64(payload.get("price"))
            } else {
                // quote 事件可能有 ask_price, bid_price, 或 price
                json_f64(payload.get("ask_price"))
                    .or_else(|| json_f64(payload.get("price")))
                    .or_else(|| json_f64(payload.get("bid_price")))
            };
            let Some(price) = price else {
                eprintln!("[twelvedata] {event_name} event missing price fields: {text}");
                return;
            };
            let Some(ts) = payload.get("timestamp").and_then(Value::as_i64) else {
                eprintln!("[twelvedata] {event_name} event missing timestamp: {text}");
                return;
            };
            // TwelveData 的 timestamp 是真实的 Unix 秒（UTC）。
            let ts_ms = if ts > 10_000_000_000 { ts } else { ts * 1000 };
            let sym = symbol.trim().to_ascii_uppercase();
            debug_log!(
                "[twelvedata] received {event_name} symbol={} price={} ts={} ts_ms={}",
                sym, price, ts, ts_ms
            );
            let _ = cmd_tx.send(Cmd::Tick { symbol: sym, price, ts_ms });
        }
        Some("subscribe-status") => {
            // TwelveData WebSocket API 的 subscribe-status 响应格式：
            // - 成功: {"event":"subscribe-status","status":"ok","success":null,"fails":null}
            // - 失败: {"event":"subscribe-status","status":"error","messages":[...]}
            let status = payload.get("status").and_then(Value::as_str);
            if let Some("error") = status {
                let messages = payload.get("messages").and_then(Value::as_array);
                eprintln!("[twelvedata] subscription failed: {messages:?}");
                next_subscribe.state = NextSubscribeState::Failed;
            } else if let Some("ok") = status {
                println!("[twelvedata] subscription success: status=ok");
                // status=ok 表示订阅成功，设置 current_subscribed
                *current_subscribed = next_subscribe.pending.first().cloned();
                next_subscribe.state = NextSubscribeState::Success;
            } else {
                eprintln!("[twelvedata] subscribe-status unknown: {text}");
            }
        }
        Some("error") => {
            eprintln!("[twelvedata] error: {text}");
        }
        _ => {}
    }
}

// ---------------------------------------------------------------------------
// main
// ---------------------------------------------------------------------------

#[tokio::main]
async fn main() -> anyhow::Result<()> {
    let addr: SocketAddr = env::var("REALTIME_BIND")
        .unwrap_or_else(|_| "127.0.0.1:8003".into())
        .parse()?;
    let analyze_url = env::var("CHAN_ANALYZE_URL")
        .unwrap_or_else(|_| "http://127.0.0.1:8002/api/chan/analyze".into());
    let twelvedata_key = env::var("TWELVEDATA_APIKEY").unwrap_or_default();
    let use_tv_ws = env::var("REALTIME_TV_WS_ENABLED")
        .map(|v| matches!(v.trim().to_ascii_lowercase().as_str(), "1" | "true" | "yes" | "on"))
        .unwrap_or(false);
    if env::var("REALTIME_TV_WS_ENABLED").is_ok() && !use_tv_ws
        && !matches!(env::var("REALTIME_TV_WS_ENABLED").unwrap_or_default().trim(), "0" | "false" | "no" | "off" | "")
    {
        eprintln!("[tv-ws] invalid REALTIME_TV_WS_ENABLED value; keeping TwelveData WS");
    }
    let tv_ws_url = env::var("TV_WS_URL").unwrap_or_else(|_| TV_WS_DEFAULT.to_string());
    let tv_ws_token = env::var("TV_WS_TOKEN").unwrap_or_default();
    if use_tv_ws && tv_ws_token.trim().is_empty() {
        eprintln!("[tv-ws] REALTIME_TV_WS_ENABLED is on but TV_WS_TOKEN is empty; server will reject connections");
    }
    let gapfill = env::var("REALTIME_GAPFILL")
        .map(|value| !matches!(value.trim().to_ascii_lowercase().as_str(), "0" | "false" | "no"))
        .unwrap_or(true);
    let max_ws_symbols = env::var("TWELVEDATA_MAX_SYMBOLS")
        .ok()
        .and_then(|value| value.trim().parse::<usize>().ok())
        .filter(|value| *value >= 1)
        .unwrap_or(8);
    // 空闲多少分钟后自动取消订阅（默认 30，0 = 不自动取消）。配置在 /etc/default/chan-realtime.env。
    let idle_unsubscribe_ms = env::var("REALTIME_IDLE_MINUTES")
        .ok()
        .and_then(|value| value.trim().parse::<i64>().ok())
        .filter(|value| *value >= 0)
        .unwrap_or(30)
        * 60_000;
    let debug = env::var("REALTIME_DEBUG")
        .map(|value| matches!(value.trim().to_ascii_lowercase().as_str(), "1" | "true" | "yes" | "on"))
        .unwrap_or(false);
    DEBUG_LOG.store(debug, Ordering::Relaxed);
    if debug {
        println!("[realtime] REALTIME_DEBUG on: verbose tick / raw-message logging enabled");
    }
    let database_url = env::var("DATABASE_URL")
        .context("DATABASE_URL is required for fetching 3m kline from database")?;
    let http = reqwest::Client::builder()
        .timeout(Duration::from_secs(60))
        .build()
        .context("failed to build HTTP client")?;
    let config = Arc::new(Config {
        analyze_url,
        twelvedata_key,
        use_tv_ws,
        tv_ws_url,
        tv_ws_token,
        http,
        gapfill,
        database_url,
        max_ws_symbols,
        idle_unsubscribe_ms,
    });

    // 可选：把结果推给 realtime_analyze_api（两个变量都配置了才启用）
    {
        let analyzer_url = env::var("REALTIME_ANALYZER_URL").unwrap_or_default().trim().to_string();
        let analyzer_secret = env::var("REALTIME_ANALYZER_SECRET").unwrap_or_default().trim().to_string();
        if !analyzer_url.is_empty() && !analyzer_secret.is_empty() {
            let (tx, rx) = mpsc::unbounded_channel::<AnalyzerPush>();
            if ANALYZER_TX.set(tx).is_ok() {
                println!("[analyzer] push enabled -> {analyzer_url}");
                tokio::spawn(analyzer_push_worker(analyzer_url, analyzer_secret, rx));
            }
        } else if !analyzer_url.is_empty() || !analyzer_secret.is_empty() {
            eprintln!(
                "[analyzer] REALTIME_ANALYZER_URL and REALTIME_ANALYZER_SECRET must both be set; push disabled"
            );
        }
    }

    let (cmd_tx, cmd_rx) = mpsc::unbounded_channel::<Cmd>();
    let (sub_tx, sub_rx) = mpsc::unbounded_channel::<SubCmd>();

    if config.use_tv_ws {
        println!("[realtime] market data source: TradingView WS");
        let (api_url, token, cmd_tx, sub_rx) = (config.tv_ws_url.clone(), config.tv_ws_token.clone(), cmd_tx.clone(), sub_rx);
        tokio::spawn(tv_ws_router(api_url, token, cmd_tx, sub_rx));
    } else {
        println!("[realtime] market data source: TwelveData WS");
        let api_key = config.twelvedata_key.clone();
        let cmd_tx = cmd_tx.clone();
        tokio::spawn(twelvedata_supervisor(api_key, cmd_tx, sub_rx));
    }

    {
        // ChanEngine 内部是 Rc/RefCell，不能跨线程；固定在独立 OS 线程的单线程 runtime 上。
        let config = Arc::clone(&config);
        std::thread::Builder::new()
            .name("chan-realtime-actor".into())
            .spawn(move || {
                let runtime = tokio::runtime::Builder::new_current_thread()
                    .enable_all()
                    .build()
                    .expect("failed to build actor runtime");
                runtime.block_on(actor_main(cmd_rx, sub_tx, config));
            })?;
    }

    let app = Router::new()
        .route("/health", get(health))
        .route("/ws/chan/realtime", get(stream))
        .with_state(AppState { cmd_tx });

    let listener = TcpListener::bind(addr).await?;
    println!("realtime Chan API listening on {addr}");
    axum::serve(listener, app).await?;
    Ok(())
}

#[cfg(test)]
mod watchlist_tests {
    use super::*;

    fn et_ms(year: i32, month: u32, day: u32, hour: u32, minute: u32) -> i64 {
        et_wall_to_utc_ms(
            NaiveDate::from_ymd_opt(year, month, day)
                .unwrap()
                .and_hms_opt(hour, minute, 0)
                .unwrap(),
        )
        .unwrap()
    }

    fn date(year: i32, month: u32, day: u32) -> NaiveDate {
        NaiveDate::from_ymd_opt(year, month, day).unwrap()
    }

    #[test]
    fn watchlist_is_normalized() {
        assert_eq!(
            parse_watchlist(" qqq, SPY ,qqq,,BRK.B,bad symbol,$$"),
            vec!["QQQ".to_string(), "SPY".to_string(), "BRK.B".to_string()]
        );
        assert!(parse_watchlist("").is_empty());
        assert!(parse_watchlist(" , ,").is_empty());
    }

    #[test]
    fn rewarm_minute_parsing() {
        assert_eq!(parse_rewarm_minute("09:13"), Some(9 * 60 + 13));
        assert_eq!(parse_rewarm_minute(" 9:05 "), Some(9 * 60 + 5));
        assert_eq!(parse_rewarm_minute("24:00"), None);
        assert_eq!(parse_rewarm_minute("09:60"), None);
        assert_eq!(parse_rewarm_minute("abc"), None);
        assert_eq!(parse_rewarm_minute("0913"), None);
    }

    #[test]
    fn rewarm_runs_once_per_weekday_before_the_open() {
        let rewarm = WATCHLIST_REWARM_DEFAULT_MINUTE;
        // 2026-12-16 是周三
        let wed = date(2026, 12, 16);
        assert_eq!(watchlist_rewarm_due(et_ms(2026, 12, 16, 9, 12), rewarm, None), None); // 还没到点
        assert_eq!(watchlist_rewarm_due(et_ms(2026, 12, 16, 9, 13), rewarm, None), Some(wed));
        assert_eq!(watchlist_rewarm_due(et_ms(2026, 12, 16, 9, 29), rewarm, None), Some(wed));
        assert_eq!(watchlist_rewarm_due(et_ms(2026, 12, 16, 9, 30), rewarm, None), None); // 开盘后不再做
        assert_eq!(watchlist_rewarm_due(et_ms(2026, 12, 16, 11, 0), rewarm, None), None);
        assert_eq!(watchlist_rewarm_due(et_ms(2026, 12, 16, 9, 20), rewarm, Some(wed)), None); // 今天已做过
        // 第二天（周四）又可以做
        assert_eq!(
            watchlist_rewarm_due(et_ms(2026, 12, 17, 9, 13), rewarm, Some(wed)),
            Some(date(2026, 12, 17))
        );
    }

    #[test]
    fn rewarm_skips_weekends() {
        let rewarm = WATCHLIST_REWARM_DEFAULT_MINUTE;
        assert_eq!(watchlist_rewarm_due(et_ms(2026, 12, 19, 9, 20), rewarm, None), None); // 周六
        assert_eq!(watchlist_rewarm_due(et_ms(2026, 12, 20, 9, 20), rewarm, None), None); // 周日
    }

    #[test]
    fn rewarm_uses_wall_clock_across_dst() {
        let rewarm = WATCHLIST_REWARM_DEFAULT_MINUTE;
        // 2027-03-14 美国夏令时开始；周一 3/15 的 09:13（美东墙钟）仍然应该触发
        assert_eq!(
            watchlist_rewarm_due(et_ms(2027, 3, 15, 9, 13), rewarm, None),
            Some(date(2027, 3, 15))
        );
        // 冬令时的 14:13 UTC 和夏令时的 13:13 UTC 都对应美东 09:13
        assert_eq!(
            watchlist_rewarm_due(et_ms(2026, 12, 16, 9, 13), rewarm, None),
            Some(date(2026, 12, 16))
        );
    }
}
