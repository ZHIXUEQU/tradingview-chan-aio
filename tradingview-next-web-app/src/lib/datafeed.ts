import { filterUsRthBars, NY_TZ, RTH_SESSION, type OhlcvBar } from "./market-session";
import { parseTimeToUnixMs } from "./offline-utils";
import { fetchChanAnalyze } from "./chan-api";
import { fetchTvHistory, subscribeTvBars, unsubscribeTvBars } from "./tv-ws-feed";

export const SUPPORTED_RESOLUTIONS = ["1", "3", "5", "15", "30", "60", "120", "240", "1D"] as const;

export type SupportedResolution = (typeof SUPPORTED_RESOLUTIONS)[number];

// tvrt supplies approximate live bars for every chart resolution. The separate
// realtime Chan backend is still restricted to 3m in TradingViewChart.
export const TV_FEED_RESOLUTIONS = SUPPORTED_RESOLUTIONS;

export type TvFeedResolution = (typeof TV_FEED_RESOLUTIONS)[number];

export const RESOLUTION_LABELS: Record<SupportedResolution, string> = {
  "1": "1m",
  "3": "3m",
  "5": "5m",
  "15": "15m",
  "30": "30m",
  "60": "1H",
  "120": "2H",
  "240": "4H",
  "1D": "1D",
};

export function isSupportedResolution(
  resolution: string,
): resolution is SupportedResolution {
  return SUPPORTED_RESOLUTIONS.includes(resolution as SupportedResolution);
}

export function isTvFeedResolution(
  resolution: SupportedResolution,
): resolution is TvFeedResolution {
  return TV_FEED_RESOLUTIONS.includes(resolution as TvFeedResolution);
}

export function toTvFeedResolution(resolution: SupportedResolution): string {
  return resolution === "1D" ? "D" : resolution;
}

type TradingViewBar = OhlcvBar;

const offlineBarsCache = new Map<string, Promise<TradingViewBar[]>>();

type DatafeedConfiguration = {
  supported_resolutions: readonly string[];
  supports_group_request: boolean;
  supports_marks: boolean;
  supports_search: boolean;
  supports_timescale_marks: boolean;
  supports_time: boolean;
};

type SymbolInfo = {
  ticker: string;
  name: string;
  full_name: string;
  description: string;
  type: string;

  session: string;
  timezone: string;

  exchange: string;
  listed_exchange: string;

  minmov: number;
  pricescale: number;
  volume_precision: number;

  has_intraday: boolean;
  intraday_multipliers: readonly string[];

  has_daily: boolean;
  supported_resolutions: readonly string[];

  data_status: "streaming";
};

type PeriodParams = {
  from: number;
  to: number;
  countBack: number;
  firstDataRequest: boolean;
};

type HistoryMetadata = {
  noData: boolean;
};

type HistoryCallback = (bars: TradingViewBar[], meta: HistoryMetadata) => void;

type ErrorCallback = (reason: string) => void;

type RealtimeCallback = (bar: TradingViewBar) => void;

type ResetCacheCallback = () => void;

type SearchSymbolResult = {
  symbol: string;
  full_name: string;
  description: string;
  exchange: string;
  ticker: string;
  type: string;
};

const DEFAULT_SYMBOL = "QQQ";
const DEFAULT_EXCHANGE = "NASDAQ";


function normalizeSymbol(symbol: string): string {
  const normalized = symbol.trim().toUpperCase();

  if (!normalized) {
    return DEFAULT_SYMBOL;
  }

  if (normalized.includes(":")) {
    return normalized.split(":").at(-1) ?? normalized;
  }

  return normalized;
}

function fetchOfflineBars(
  ticker: string,
  resolution: SupportedResolution,
): Promise<TradingViewBar[]> {
  const key = `${ticker}:${resolution}`;
  const cached = offlineBarsCache.get(key);
  if (cached) return cached;

  const request = fetchChanAnalyze(ticker, resolution)
    .then((data) => data.raw_kline_list
      .map((item) => ({
        // API K-line times are UTC; normalize to the NY-session timestamps
        // used by this chart's RTH TradingView symbol configuration.
        time: parseTimeToUnixMs(item.time, false),
        open: item.open,
        high: item.high,
        low: item.low,
        close: item.close,
        volume: item.volume ?? 0,
      }))
      .filter((bar) => Number.isFinite(bar.time))
      .sort((a, b) => a.time - b.time))
    .catch((error: unknown) => {
      offlineBarsCache.delete(key);
      throw error;
    });

  offlineBarsCache.set(key, request);
  return request;
}

function mergeBarsByTime(...sources: TradingViewBar[][]): TradingViewBar[] {
  const byTime = new Map<number, TradingViewBar>();
  for (const bars of sources) {
    for (const bar of bars) byTime.set(bar.time, bar);
  }
  return [...byTime.values()].sort((a, b) => a.time - b.time);
}

function selectHistoricalBars(
  bars: TradingViewBar[],
  period: PeriodParams,
): TradingViewBar[] {
  const fromMs = period.from * 1_000;
  const toMs = period.to * 1_000;
  const inRange = bars.filter((bar) => bar.time >= fromMs && bar.time < toMs);

  if (inRange.length >= period.countBack || period.countBack <= 0) {
    return inRange;
  }

  const firstRangeTime = inRange[0]?.time ?? toMs;
  const earlier = bars.filter((bar) => bar.time < firstRangeTime);
  const needed = period.countBack - inRange.length;
  return [...earlier.slice(-needed), ...inRange];
}

function makeSymbolInfo(symbolName: string): SymbolInfo {
  const ticker = normalizeSymbol(symbolName);

  return {
    ticker,
    name: ticker,
    full_name: `${DEFAULT_EXCHANGE}:${ticker}`,
    description: ticker,
    type: "stock",

    timezone: NY_TZ,
    session: RTH_SESSION,

    exchange: DEFAULT_EXCHANGE,
    listed_exchange: DEFAULT_EXCHANGE,

    minmov: 1,
    pricescale: 100,
    volume_precision: 0,

    has_intraday: true,
  intraday_multipliers: ["1", "3", "5", "15", "30", "60", "120", "240"],

  has_daily: true,
    supported_resolutions: SUPPORTED_RESOLUTIONS,

    data_status: "streaming",
  };
}

export function createTvDatafeed() {
  return {
    onReady(callback: (config: DatafeedConfiguration) => void): void {
      window.setTimeout(() => {
        callback({
          supported_resolutions: SUPPORTED_RESOLUTIONS,
          supports_group_request: false,
          supports_marks: false,
          supports_search: true,
          supports_timescale_marks: false,
          supports_time: true,
        });
      }, 0);
    },

    searchSymbols(
      userInput: string,
      _exchange: string,
      _symbolType: string,
      onResultReadyCallback: (symbols: SearchSymbolResult[]) => void,
    ): void {
      const ticker = normalizeSymbol(userInput);

      if (!ticker) {
        onResultReadyCallback([]);
        return;
      }

      onResultReadyCallback([
        {
          symbol: ticker,
          full_name: `${DEFAULT_EXCHANGE}:${ticker}`,
          description: ticker,
          exchange: DEFAULT_EXCHANGE,
          ticker,
          type: "stock",
        },
      ]);
    },

    resolveSymbol(
      symbolName: string,
      onSymbolResolvedCallback: (symbolInfo: SymbolInfo) => void,
      onResolveErrorCallback: (reason: string) => void,
    ): void {
        window.setTimeout(() => {
        try {
          onSymbolResolvedCallback(makeSymbolInfo(symbolName));
        } catch (error) {
          onResolveErrorCallback(
            error instanceof Error ? error.message : String(error),
          );
        }
      }, 0);
    },

    async getBars(
      symbolInfo: SymbolInfo,
      resolution: string,
      periodParams: PeriodParams,
      onHistoryCallback: HistoryCallback,
      onErrorCallback: ErrorCallback,
    ): Promise<void> {
      try {
        if (!isSupportedResolution(resolution)) {
          onErrorCallback(
            `Unsupported resolution: ${resolution}. ` +
              `Supported: ${SUPPORTED_RESOLUTIONS.join(", ")}`,
          );
          return;
        }

        const symbol = normalizeSymbol(symbolInfo.ticker);

        const [offlineBars, tvBars] = await Promise.all([
          fetchOfflineBars(symbol, resolution),
          isTvFeedResolution(resolution)
            ? fetchTvHistory(
                symbol,
                toTvFeedResolution(resolution),
                Math.min(Math.max(periodParams.countBack, 500), 5000),
              )
                .then(filterUsRthBars)
                .catch((error: unknown) => {
                  console.warn("[TV WS bars] history unavailable", { symbol, resolution, error });
                  return [];
                })
            : Promise.resolve([]),
        ]);
        // Chan API supplies the configured resolutions; TV WS bars replace overlapping recent bars.
        // Use all cached/offline history, letting TV WS replace overlapping recent bars.
        const mergedBars = mergeBarsByTime(offlineBars, tvBars);
        const barsForWindow = selectHistoricalBars(mergedBars, periodParams);

        console.info("[TV WS bars]", {
          symbol,
          resolution,
          countBack: periodParams.countBack,
          offlineBarsAvailable: offlineBars.length,
          tvBarsAvailable: tvBars.length,
          mergedBarsAvailable: mergedBars.length,
          barsReturned: barsForWindow.length,
          firstDataRequest: periodParams.firstDataRequest,
        });

        onHistoryCallback(barsForWindow, {
          noData: barsForWindow.length === 0,
        });
      } catch (error) {
        onErrorCallback(error instanceof Error ? error.message : String(error));
      }
    },

    /**
     * Charting Library 在需要当前 symbol/resolution 实时 bar 时调用。
     *
     * TV WebSocket resolutions receive complete bar updates from the server.
     */
    subscribeBars(
      symbolInfo: SymbolInfo,
      resolution: string,
      onRealtimeCallback: RealtimeCallback,
      subscriberUID: string,
      onResetCacheNeededCallback?: ResetCacheCallback,
    ): void {
      if (!isSupportedResolution(resolution) || !isTvFeedResolution(resolution)) {
        console.warn(
          "[TradingView] unsupported realtime resolution",
          resolution,
        );
        return;
      }

      const symbol = normalizeSymbol(symbolInfo.ticker);

      console.info("[TradingView] subscribeBars", {
        symbol,
        resolution,
        subscriberUID,
      });

      subscribeTvBars(
        subscriberUID,
        symbol,
        toTvFeedResolution(resolution),
        onRealtimeCallback,
        onResetCacheNeededCallback,
      );
    },

    unsubscribeBars(subscriberUID: string): void {
      console.info("[TradingView] unsubscribeBars", {
        subscriberUID,
      });

      unsubscribeTvBars(subscriberUID);
    },
  };
}
