/**
 * Placeholder PineJS indicators for TD9 BSP List overlay.
 */

export const TD9_BSP_STUDY_NAME = "TD9 Labels BSP List";

type PineJSLike = {
  Std: {
    close: (context: unknown) => number;
  };
};

export function createTd9BspPlaceholder(PineJS: PineJSLike) {
  return {
    name: TD9_BSP_STUDY_NAME,
    metainfo: {
      _metainfoVersion: 53,
      id: "td9_bsp@tv-basicstudies-1",
      description: TD9_BSP_STUDY_NAME,
      shortDescription: TD9_BSP_STUDY_NAME,
      isCustomIndicator: true,
      is_price_study: true,
      is_hidden_study: false,
      isTVScript: false,
      isTVScriptStub: false,
      format: {
        type: "inherit",
      },
      plots: [
        {
          id: "plot_0",
          type: "line",
        },
      ],
      styles: {
        plot_0: {
          title: TD9_BSP_STUDY_NAME,
          histogramBase: 0,
        },
      },
      defaults: {
        styles: {
          plot_0: {
            linestyle: 0,
            linewidth: 1,
            plottype: 2,
            trackPrice: false,
            transparency: 100,
            visible: false,
            color: "#000000",
          },
        },
        precision: 2,
        inputs: {},
      },
      inputs: [],
    },
    constructor: function (this: any) {
      this.main = function (context: any) {
        return [PineJS.Std.close(context)];
      };
    },
  };
}


/* ========================================================================== *
 * 神奇九转 (TD9) —— 数据采集指标
 *
 * 这个指标本身不画任何东西(和上面的占位指标一样,只有一条隐藏的线),
 * 它的作用是:
 *   1. 作为"开关": 图上有它 → 显示九转数字; 删掉它 → 数字消失。
 *   2. 在 main() 里把每根 K 线(历史 + 实时 tick)的 time/high/low/close 记进
 *      一个模块级 store,供 td9-overlay.ts 计算并用 shape 画出 1-9。
 * 这样可以做到"计数到 9 时往回补画 1-9",并且切换周期/实时更新都能跟着刷新。
 * ========================================================================== */

export const TD9_STUDY_NAME = "Magic Nine Turn (TD9)";

export type Td9Bar = {
  /** Unix 秒 */
  time: number;
  high: number;
  low: number;
  close: number;
};

type Td9PineJS = {
  Std: {
    close: (context: unknown) => number;
    high: (context: unknown) => number;
    low: (context: unknown) => number;
    time: (context: unknown) => number;
  };
};

const td9BarStore = new Map<number, Td9Bar>();
let td9LastCallTime = Number.NEGATIVE_INFINITY;
let td9StoreKey = "";
let td9Revision = 0;

/** 当前已采集的 K 线(按时间升序)。 */
export function getTd9Bars(): Td9Bar[] {
  return Array.from(td9BarStore.values()).sort((a, b) => a.time - b.time);
}

/** 每次采集到新数据就 +1,供轮询判断是否需要重绘。 */
export function getTd9Revision(): number {
  return td9Revision;
}

export function createTd9Indicator(PineJS: Td9PineJS) {
  return {
    name: TD9_STUDY_NAME,
    metainfo: {
      _metainfoVersion: 53,
      id: "td9_magic_nine@tv-basicstudies-1",
      description: TD9_STUDY_NAME,
      shortDescription: "TD9",
      isCustomIndicator: true,
      is_price_study: true,
      is_hidden_study: false,
      isTVScript: false,
      isTVScriptStub: false,
      format: { type: "inherit" },
      plots: [{ id: "plot_0", type: "line" }],
      styles: {
        plot_0: { title: TD9_STUDY_NAME, histogramBase: 0 },
      },
      defaults: {
        styles: {
          plot_0: {
            linestyle: 0,
            linewidth: 1,
            plottype: 2,
            trackPrice: false,
            transparency: 100,
            visible: false,
            color: "#000000",
          },
        },
        precision: 2,
        inputs: {},
      },
      inputs: [],
    },
    constructor: function (this: any) {
      this.main = function (context: any) {
        const timeMs = PineJS.Std.time(context);
        const close = PineJS.Std.close(context);

        if (Number.isFinite(timeMs)) {
          const key = `${context?.symbol?.ticker ?? ""}|${context?.symbol?.period ?? ""}`;
          // 时间倒退或品种/周期变化 = 指标从头重算一遍,清空旧数据
          if (timeMs < td9LastCallTime || key !== td9StoreKey) {
            td9BarStore.clear();
            td9StoreKey = key;
          }
          td9LastCallTime = timeMs;

          td9BarStore.set(timeMs, {
            time: Math.floor(timeMs / 1000),
            high: PineJS.Std.high(context),
            low: PineJS.Std.low(context),
            close,
          });
          td9Revision += 1;
        }

        return [close];
      };
    },
  };
}
