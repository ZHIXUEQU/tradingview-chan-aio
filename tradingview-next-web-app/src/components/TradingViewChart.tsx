"use client";

import { useEffect, useRef } from "react";

import {
  createTvDatafeed,
  isSupportedResolution,
  type SupportedResolution,
} from "@/lib/datafeed";
import { createLadderMaIndicator } from "@/lib/indicators/ladder-ma";
import { createMarIndicator } from "@/lib/indicators/mar";
import { createMrmcIndicator } from "@/lib/indicators/mrmc";
import {
  CHAN_THEORY_STUDY_NAME,
  createChanTheoryPlaceholder,
  createPivotSrPlaceholder,
  PIVOT_SR_STUDY_NAME,
} from "@/lib/indicators/chan-placeholder";
import { NY_TZ } from "@/lib/market-session";
import {
  fetchChanAnalyze,
  fetchPivotSr,
  isChanSupportedResolution,
  type ChanAnalyzeResult,
} from "@/lib/chan-api";
import {
  subscribeChanRealtime,
  type RealtimeChanResult,
} from "@/lib/chan-realtime";
import {
  clearShapes,
  drawChanTheory,
  drawPivotSrZones,
  parseTimeToUnixSec,
  type ChartApi,
  type ShapeId,
} from "@/lib/chan-shapes";
import {
  LAST_LAYOUT_ID,
  LAST_LAYOUT_NAME,
  parseLayoutState,
  readStoredLayout,
  removeStoredLayout,
  writeStoredLayout,
  type StoredChartLayout,
} from "@/lib/chart-layout-storage";

declare global {
  interface Window {
    TradingView?: {
      widget: new (options: Record<string, unknown>) => {
        onChartReady: (callback: () => void) => void;

        activeChart: () => ChartApi & {
          symbol: () => string;
          resolution: () => string;
          getAllStudies: () => Array<{
            id?: string | number;
            name?: string;
            description?: string;
          }>;
          onSymbolChanged: () => {
            subscribe: (obj: null, fn: () => void) => void;
          };
          onIntervalChanged: () => {
            subscribe: (obj: null, fn: () => void) => void;
          };
          onVisibleRangeChanged: () => {
            subscribe: (obj: null, fn: () => void) => void;
            unsubscribe?: (obj: null, fn: () => void) => void;
          };
          getVisibleRange?: () => { from: number; to: number };
          createStudy: (
            name: string,
            forceOverlay?: boolean,
            lock?: boolean,
          ) => string | Promise<string>;
        };

        save: (callback: (state: object) => void) => void;
        subscribe: (event: string, callback: () => void) => void;
        unsubscribe?: (event: string, callback: () => void) => void;

        remove: () => void;
      };
    };
  }
}

type TradingViewChartProps = {
  symbol: string;
  interval: SupportedResolution;
};

const SCRIPT_ID = "tradingview-charting-library";
const CHART_CONTAINER_ID = "tv_chart_container";

/** How often (ms) to poll getAllStudies() to detect indicator add/remove. */
const STUDY_POLL_MS = 800;

/** Debounce window for persisting the chart layout after a user change. */
const LAYOUT_SAVE_DEBOUNCE_MS = 800;

function formatUtcForChanShapes(timestampMs: number): string {
  const parts = new Intl.DateTimeFormat("en-CA", {
    timeZone: "America/New_York",
    year: "numeric", month: "2-digit", day: "2-digit",
    hour: "2-digit", minute: "2-digit", second: "2-digit", hourCycle: "h23",
  }).formatToParts(new Date(timestampMs));
  const value = (type: string) => parts.find((part) => part.type === type)?.value ?? "00";
  return `${value("year")}-${value("month")}-${value("day")} ${value("hour")}:${value("minute")}:${value("second")}`;
}

/**
 * Compare two chart viewports.
 *
 * The chart reports fractional from/to values while a zoom is animating, so an
 * exact comparison would keep triggering redraws. A sub-second delta is not
 * visually meaningful for shape clipping.
 */
function isSameChartRange(
  a: { from: number; to: number } | null,
  b: { from: number; to: number } | null,
): boolean {
  if (a == null || b == null) return a === b;
  return Math.abs(a.from - b.from) < 0.5 && Math.abs(a.to - b.to) < 0.5;
}

function loadChartingLibrary(): Promise<void> {
  if (window.TradingView) {
    return Promise.resolve();
  }

  return new Promise((resolve, reject) => {
    const existingScript = document.getElementById(
      SCRIPT_ID,
    ) as HTMLScriptElement | null;

    if (existingScript) {
      existingScript.addEventListener("load", () => resolve(), { once: true });
      existingScript.addEventListener(
        "error",
        () => reject(new Error("Failed to load TradingView Charting Library.")),
        { once: true },
      );
      return;
    }

    const script = document.createElement("script");
    script.id = SCRIPT_ID;
    script.src = "/charting_library/charting_library.standalone.js";
    script.async = true;
    script.onload = () => resolve();
    script.onerror = () =>
      reject(
        new Error(
          "Failed to load /charting_library/charting_library.standalone.js",
        ),
      );

    document.head.appendChild(script);
  });
}

/**
 * High-level save/load adapter backed by a single localStorage record.
 * The library calls these when the user uses the header save/load UI.
 * Automatic persistence uses `widget.save()` directly so it never prompts.
 */
function createLocalStorageSaveAdapter() {
  const empty = async () => undefined;

  return {
    getAllCharts: async () => {
      const layout = readStoredLayout();
      return layout ? [toChartMeta(layout)] : [];
    },
    removeChart: async () => {
      removeStoredLayout();
    },
    saveChart: async (chartData: {
      name: string;
      symbol: string;
      resolution: string;
      content: string;
    }) => {
      writeStoredLayout({
        id: LAST_LAYOUT_ID,
        name: chartData.name || LAST_LAYOUT_NAME,
        symbol: chartData.symbol,
        resolution: chartData.resolution,
        content: chartData.content,
        timestamp: Math.floor(Date.now() / 1000),
      });
      return LAST_LAYOUT_ID;
    },
    getChartContent: async () => readStoredLayout()?.content ?? "",
    getAllStudyTemplates: async () => [],
    removeStudyTemplate: empty,
    saveStudyTemplate: empty,
    getStudyTemplateContent: async () => "",
    getDrawingTemplates: async () => [],
    loadDrawingTemplate: async () => "",
    removeDrawingTemplate: empty,
    saveDrawingTemplate: empty,
    getChartTemplateContent: async () => ({}),
    getAllChartTemplates: async () => [],
    saveChartTemplate: empty,
    removeChartTemplate: empty,
  };
}

function toChartMeta(layout: StoredChartLayout) {
  return {
    id: layout.id,
    name: layout.name,
    symbol: layout.symbol,
    resolution: layout.resolution,
    timestamp: layout.timestamp,
  };
}

export default function TradingViewChart({
  symbol,
  interval,
}: TradingViewChartProps) {
  const widgetRef = useRef<{ remove: () => void } | null>(null);

  useEffect(() => {
    let disposed = false;
    let pollTimer: number | null = null;
    let visibleRangeRefreshTimer: number | null = null;
    let layoutSaveTimer: number | null = null;

    // Per-overlay state: shape IDs and whether the study is currently active.
    const chanShapeIds: ShapeId[] = [];
    let chanEnabled = false;
    // Cleanup function for the realtime Chan WebSocket, if connected.
    let chanRealtimeCleanup: (() => void) | null = null;

    const pivotShapeIds: ShapeId[] = [];
    let pivotEnabled = false;

    async function initializeChart() {
      if (!isSupportedResolution(interval)) {
        throw new Error(`Unsupported interval: ${interval}`);
      }

      await loadChartingLibrary();

      if (disposed || !window.TradingView) return;

      widgetRef.current?.remove();
      widgetRef.current = null;

      const storedLayout = readStoredLayout();
      const savedState = storedLayout
        ? parseLayoutState(storedLayout.content)
        : null;

      const widget = new window.TradingView.widget({
        container: CHART_CONTAINER_ID,
        library_path: "/charting_library/",

        datafeed: createTvDatafeed(),

        // A restored layout already carries its own symbol and resolution.
        // Passing symbol here would override that saved symbol.
        ...(savedState
          ? { saved_data: savedState }
          : {
              symbol: symbol.trim().toUpperCase() || "QQQ",
              interval,
            }),

        timezone: NY_TZ,
        locale: "en",

        autosize: true,
        fullscreen: false,
        theme: "dark",

        // Header save/load talks to this adapter; it writes one localStorage record.
        client_id: "tradingview-chan",
        user_id: "local",
        auto_save_delay: 1,
        save_load_adapter: createLocalStorageSaveAdapter(),

        custom_indicators_getter: (PineJS: unknown) => {
          return Promise.resolve([
            createLadderMaIndicator(PineJS as never),
            createMarIndicator(PineJS as never),
            createMrmcIndicator(PineJS as never),
            createChanTheoryPlaceholder(PineJS as never),
            createPivotSrPlaceholder(PineJS as never),
          ]);
        },

        enabled_features: [
          "header_widget",
          "header_resolutions",
          "left_toolbar",
          "items_favoriting",
        ],

        disabled_features: [
          "use_localstorage_for_settings",
          "pre_post_market_sessions",
          "study_templates",
          "timeframes_toolbar",
          "create_volume_indicator_by_default",
        ],

        overrides: {
          "mainSeriesProperties.candleStyle.upColor": "#26A69A",
          "mainSeriesProperties.candleStyle.downColor": "#EF5350",
          "mainSeriesProperties.candleStyle.borderUpColor": "#26A69A",
          "mainSeriesProperties.candleStyle.borderDownColor": "#EF5350",
          "mainSeriesProperties.candleStyle.wickUpColor": "#26A69A",
          "mainSeriesProperties.candleStyle.wickDownColor": "#EF5350",

          "paneProperties.background": "#0B0E11",
          "paneProperties.backgroundType": "solid",

          "paneProperties.vertGridProperties.color": "#1D242C",
          "paneProperties.horzGridProperties.color": "#1D242C",

          "scalesProperties.textColor": "#AAB2BF",
          "scalesProperties.lineColor": "#2B3139",

          "mainSeriesProperties.showPriceLine": true,
        },
      });

      widgetRef.current = widget;

      widget.onChartReady(() => {
        if (disposed) return;

        const chart = widget.activeChart();

        // First visit has no saved layout, so seed the default study.
        // A restored layout already contains whatever the user last chose.
        if (!savedState) {
          try {
            chart.createStudy("Realtime Ladder + MA", true, false);
            console.info("[TradingView] Realtime Ladder + MA study added.");
          } catch (error) {
            console.error(
              "[TradingView] Failed to add Realtime Ladder + MA study:",
              error,
            );
          }
        } else {
          console.info("[TradingView] restored last layout", {
            symbol: storedLayout?.symbol,
            resolution: storedLayout?.resolution,
          });
        }

        const persistLayout = () => {
          if (disposed) return;
          widget.save((state) => {
            if (disposed) return;
            writeStoredLayout({
              id: LAST_LAYOUT_ID,
              name: LAST_LAYOUT_NAME,
              symbol: chart.symbol(),
              resolution: chart.resolution(),
              content: JSON.stringify(state),
              timestamp: Math.floor(Date.now() / 1000),
            });
          });
        };

        const schedulePersistLayout = () => {
          if (layoutSaveTimer !== null) {
            window.clearTimeout(layoutSaveTimer);
          }
          layoutSaveTimer = window.setTimeout(() => {
            layoutSaveTimer = null;
            persistLayout();
          }, LAYOUT_SAVE_DEBOUNCE_MS);
        };

        widget.subscribe("onAutoSaveNeeded", schedulePersistLayout);
        // Capture the seeded default (or confirm the restore) once ready.
        schedulePersistLayout();

        // ----------------------------------------------------------------
        // Helper: check if a named study is currently on the chart.
        // ----------------------------------------------------------------
        function hasStudy(studyName: string): boolean {
          const studies = chart.getAllStudies?.() ?? [];
          return studies.some((s) =>
            String(s.name ?? s.description ?? "")
              .toLowerCase()
              .includes(studyName.toLowerCase()),
          );
        }

        // ----------------------------------------------------------------
        // Helper: get current ticker and resolution from the chart.
        // ----------------------------------------------------------------
        function currentTicker(): string {
          const symbol = chart.symbol().trim().toUpperCase();
          const ticker = symbol.includes(":") ? symbol.split(":").at(-1) ?? symbol : symbol;
          return ticker.split(".")[0];
        }

        function currentResolution(): string {
          return chart.resolution();
        }

        // ----------------------------------------------------------------
        // Chan Theory overlay
        // ----------------------------------------------------------------
        let chanRefreshInProgress = false;
        let chanRefreshQueued = false;
        let chanAnalyzeCache: {
          key: string;
          data: ChanAnalyzeResult;
        } | null = null;
        // Viewport the current shapes were clipped for. The study poller
        // runs every STUDY_POLL_MS; without this guard the whole overlay would
        // be cleared and rebuilt on every tick even when nothing moved.
        let chanDrawnRange: { from: number; to: number } | null = null;
        // Bumped whenever the effective data changes (realtime snapshot in/out),
        // so the poller can redraw even when the viewport is unchanged.
        let chanDataRevision = 0;
        let chanDrawnRevision = 0;

        // ----------------------------------------------------------------
        // Realtime snapshot (3m only)
        // ----------------------------------------------------------------
        let chanRealtimeResult: RealtimeChanResult | null = null;
        let chanRealtimeKey: string | null = null;

        function stopChanRealtime(): void {
          chanRealtimeCleanup?.();
          chanRealtimeCleanup = null;
          chanRealtimeKey = null;
          chanRealtimeResult = null;
          chanDataRevision += 1;
        }

        function ensureChanRealtime(ticker: string, res: string): void {
          // The realtime backend currently only serves 3m.
          if (res !== "3") {
            stopChanRealtime();
            return;
          }

          const key = `${ticker}:${res}`;
          if (chanRealtimeKey === key) return;

          stopChanRealtime();
          chanRealtimeKey = key;
          chanRealtimeCleanup = subscribeChanRealtime(
            ticker,
            res,
            (result) => {
              console.log("[TradingViewChart] onResult called", {
                disposed,
                chanRealtimeKey,
                key,
                bi_count: result.bi_list?.length,
              });
              if (disposed || chanRealtimeKey !== key) {
                console.warn("[TradingViewChart] onResult rejected: disposed or key mismatch");
                return;
              }
              console.log("[TradingViewChart] updating chanRealtimeResult");
              chanRealtimeResult = result;
              // Force the poller to redraw with the fresh snapshot.
              chanDataRevision += 1;
              chanDrawnRange = null;
            },
            (message) => {
              console.warn("[Chan Theory] realtime error:", message);
            },
          );
        }

        function currentChanData(): ChanAnalyzeResult | RealtimeChanResult | null {
          return chanRealtimeResult ?? chanAnalyzeCache?.data ?? null;
        }

        async function refreshChanOverlay(): Promise<void> {
          if (chanRefreshInProgress) {
            chanRefreshQueued = true;
            return;
          }
          const enabled = hasStudy(CHAN_THEORY_STUDY_NAME);

          if (!enabled) {
            if (chanEnabled) {
              clearShapes(chart, chanShapeIds);
              stopChanRealtime();
              chanDrawnRange = null;
              chanEnabled = false;
            }
            return;
          }

          const res = currentResolution();
          const ticker = currentTicker();
          const key = `${ticker}:${res}`;
          const cacheChanged = chanAnalyzeCache?.key !== key;
          const needsRedraw = !chanEnabled || cacheChanged;
          const visibleRange = chart.getVisibleRange?.() ?? null;

          if (
            !needsRedraw &&
            chanDrawnRevision === chanDataRevision &&
            isSameChartRange(visibleRange, chanDrawnRange)
          ) {
            // Cached shapes already match this viewport; skip the rebuild.
            return;
          }

          chanRefreshInProgress = true;
          try {
            if (needsRedraw) {
              clearShapes(chart, chanShapeIds);
              stopChanRealtime();
              chanDrawnRange = null;
              chanEnabled = true;

              if (!isChanSupportedResolution(res)) {
                console.info(
                  `[Chan Theory] resolution ${res} not supported by backend, skipping.`,
                );
                return;
              }

              if (chanAnalyzeCache?.key !== key) {
                const data = await fetchChanAnalyze(ticker, res);
                if (disposed) return;
                chanAnalyzeCache = { key, data };
              }

              // Always fetch the complete offline analysis first, then open
              // the realtime session. Offline history is drawn immediately;
              // the first realtime snapshot replaces it once it arrives.
              ensureChanRealtime(ticker, res);
            }

            const data = currentChanData();
            if (!data) return;
            // Remember which snapshot this render used; if a newer realtime
            // message arrives mid-draw the poller will redraw next cycle.
            const drawRevision = chanDataRevision;

            // Shapes are deliberately limited to the current viewport. Recreate
            // them from the latest full cached result whenever the user
            // pans/zooms or a new realtime snapshot arrives.
            clearShapes(chart, chanShapeIds);
            const newIds = await drawChanTheory(
              chart,
              data.raw_kline_list,
              data.bi_list,
              data.zs_list,
              data.bsp_list,
              visibleRange,
            );
            if (disposed) return;
            chanShapeIds.push(...newIds);
            chanDrawnRange = visibleRange;
            chanDrawnRevision = drawRevision;
            console.info("[Chan Theory] drawn", {
              source: chanRealtimeResult ? "realtime" : "offline",
              bi: data.bi_list.length,
              zs: data.zs_list.length,
              bsp: data.bsp_list.length,
              shapes: newIds.length,
              visibleRange,
            });
          } catch (err) {
            console.error("[Chan Theory] fetch/draw failed", err);
          } finally {
            chanRefreshInProgress = false;
            if (chanRefreshQueued && !disposed) {
              chanRefreshQueued = false;
              void refreshChanOverlay();
            }
          }
        }

        // ----------------------------------------------------------------
        // Pivot S/R overlay
        // ----------------------------------------------------------------
        async function refreshPivotOverlay(forceRedraw = false): Promise<void> {
          const enabled = hasStudy(PIVOT_SR_STUDY_NAME);

          if (!enabled) {
            if (pivotEnabled) {
              clearShapes(chart, pivotShapeIds);
              pivotEnabled = false;
            }
            return;
          }

          if (!pivotEnabled || forceRedraw) {
            clearShapes(chart, pivotShapeIds);
            pivotEnabled = true;

            const res = currentResolution();

            if (!isChanSupportedResolution(res)) {
              console.info(
                `[Pivot S/R] resolution ${res} not supported by backend, skipping.`,
              );
              return;
            }

            try {
              const data = await fetchPivotSr(currentTicker(), res);
              if (disposed) return;

              const newIds = await drawPivotSrZones(
                chart,
                data.resistance_zones,
                data.support_zones,
              );

              pivotShapeIds.push(...newIds);

              console.info("[Pivot S/R] drawn", {
                resistance: data.resistance_zones.length,
                support: data.support_zones.length,
                shapes: newIds.length,
              });
            } catch (err) {
              console.error("[Pivot S/R] fetch/draw failed", err);
            }
          }
        }

        // ----------------------------------------------------------------
        // On symbol or interval change: clear all overlay shapes and reset
        // state so the next poll re-evaluates from scratch.
        // ----------------------------------------------------------------
        function onChartContextChanged(): void {
          if (visibleRangeRefreshTimer !== null) {
            window.clearTimeout(visibleRangeRefreshTimer);
            visibleRangeRefreshTimer = null;
          }
          clearShapes(chart, chanShapeIds);
          stopChanRealtime();
          chanDrawnRange = null;
          chanRefreshQueued = false;
          chanEnabled = false;
          chanAnalyzeCache = null;

          clearShapes(chart, pivotShapeIds);
          pivotEnabled = false;
        }

        chart.onSymbolChanged().subscribe(null, onChartContextChanged);
        chart.onIntervalChanged().subscribe(null, onChartContextChanged);

        const onVisibleRangeChanged = () => {
          if (visibleRangeRefreshTimer !== null) {
            window.clearTimeout(visibleRangeRefreshTimer);
          }
          visibleRangeRefreshTimer = window.setTimeout(() => {
            visibleRangeRefreshTimer = null;
            void refreshChanOverlay();
          }, 150);
        };
        chart.onVisibleRangeChanged().subscribe(null, onVisibleRangeChanged);

        // ----------------------------------------------------------------
        // Polling loop: detect study add/remove every STUDY_POLL_MS ms.
        // On the very first tick pass forceRedraw=true so newly added
        // studies render immediately.
        // ----------------------------------------------------------------
        let firstPoll = true;

        pollTimer = window.setInterval(() => {
          if (disposed) return;

          void refreshChanOverlay();
          void refreshPivotOverlay(firstPoll);

          firstPoll = false;
        }, STUDY_POLL_MS);
      });
    }

    void initializeChart().catch((error) => {
      console.error("[TradingView] Chart initialization failed:", error);
    });

    return () => {
      disposed = true;

      chanRealtimeCleanup?.();
      chanRealtimeCleanup = null;

      if (pollTimer !== null) {
        window.clearInterval(pollTimer);
      }
      if (visibleRangeRefreshTimer !== null) {
        window.clearTimeout(visibleRangeRefreshTimer);
      }
      if (layoutSaveTimer !== null) {
        window.clearTimeout(layoutSaveTimer);
      }

      widgetRef.current?.remove();
      widgetRef.current = null;
    };
  }, [symbol, interval]);

  return (
    <div
      id={CHART_CONTAINER_ID}
      style={{
        width: "100%",
        height: "100%",
        minHeight: 0,
      }}
    />
  );
}
