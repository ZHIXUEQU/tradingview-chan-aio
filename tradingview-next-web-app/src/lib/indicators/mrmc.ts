/**
 * PineJS port of mrmc.pine (Pine v6, overlay=false).
 *
 * DIFF / DEA / MACD histogram plus the 抄底 and 卖出 marks.
 * Charting Library has no barssince and no variable-length lowest/highest.
 * Extremes are kept with a rolling window that resets on each cross, which
 * matches ta.lowest / ta.highest over "bars since the cross".
 */

export const MRMC_STUDY_NAME = "MRMC";

const MAX_LOOKBACK = 4999;

type PineSeries = {
  get: (n?: number) => number;
  set: (value: number) => void;
};

type PineContext = {
  new_var: (value?: number) => PineSeries;
  new_unlimited_var: (value?: number) => PineSeries;
  setMinimumAdditionalDepth?: (value: number) => void;
};

type PineJSLike = {
  Std: {
    close: (context: PineContext) => number;
    ema: (source: PineSeries, length: number, context: PineContext) => number;
    na: (value?: number) => boolean;
  };
};

type InputCallback = (index: number) => number;

function isNaNValue(value: number): boolean {
  return typeof value !== "number" || value !== value;
}

function finite(value: number): number | null {
  return typeof value === "number" && !isNaNValue(value) && Number.isFinite(value)
    ? value
    : null;
}

function boolNum(value: boolean): number {
  return value ? 1 : 0;
}

function isTrue(value: number): boolean {
  return value === 1;
}

/** Pine `src[offset]`, or NaN when the offset is outside loaded history. */
function seriesAt(series: PineSeries, offset: number): number {
  if (!Number.isFinite(offset) || offset < 0) return NaN;
  const value = series.get(offset);
  return finite(value) === null ? NaN : value;
}

/**
 * Pine `safe_ref_float`. An offset past the loaded history reads as NaN,
 * which is the same result as `offset > bar_index`.
 */
function safeRefFloat(series: PineSeries, offset: number): number {
  if (offset < 0) return NaN;
  return seriesAt(series, offset);
}

/** Pine `safe_ref_bool`: false when the offset is outside history. */
function safeRefBool(series: PineSeries, offset: number): boolean {
  if (offset < 0) return false;
  const value = series.get(offset);
  return finite(value) !== null && isTrue(value);
}

/**
 * Pine `nz(ta.barssince(flag), bar_index)`, capped at 4999.
 *
 * `prevCountSeries` stores the previous bar's count. NaN means the flag has
 * never been true, which is `ta.barssince` before its first hit. `bar_index`
 * is not available here, so that stand-in grows by one bar per call and is
 * what `nz(..., bar_index)` uses.
 */
function cappedBarsSince(flag: boolean, prevCountSeries: PineSeries): number {
  if (flag) return 0;
  const previous = prevCountSeries.get(1);
  // The first stored value is 0, so a flag that has never fired still grows
  // one bar at a time: 0, 1, 2, ... matching nz(na, bar_index).
  const base = isNaNValue(previous) ? 0 : previous;
  return Math.min(base + 1, MAX_LOOKBACK);
}

/**
 * Pine `ta.lowest` / `ta.highest` since the matching cross.
 *
 * On a cross the window is only the current bar. Otherwise the previous
 * extreme is combined with the current value, which is the same result as
 * scanning `barsSince + 1` bars. NaN until the source itself is valid.
 */
function rollingExtreme(
  value: number,
  reset: boolean,
  previousExtreme: number,
  mode: "lowest" | "highest",
): number {
  const current = finite(value);
  if (current === null) return NaN;
  if (reset) return current;
  const previous = finite(previousExtreme);
  if (previous === null) return current;
  return mode === "lowest"
    ? Math.min(previous, current)
    : Math.max(previous, current);
}

export function createMrmcIndicator(PineJS: PineJSLike) {
  return {
    name: MRMC_STUDY_NAME,
    metainfo: {
      _metainfoVersion: 53,
      id: "mrmc@tv-basicstudies-1",
      description: MRMC_STUDY_NAME,
      shortDescription: "MRMC Signals",
      isCustomIndicator: true,
      is_price_study: false,
      is_hidden_study: false,
      isTVScript: false,
      isTVScriptStub: false,
      format: {
        type: "price",
        precision: 4,
      },
      plots: [
        { id: "diff", type: "line" },
        { id: "dea", type: "line" },
        { id: "macd", type: "line" },
        { id: "macdColor", type: "colorer", target: "macd", palette: "macdPalette" },
        { id: "buy", type: "chars" },
        { id: "sell", type: "chars" },
      ],
      palettes: {
        macdPalette: {
          colors: {
            0: { name: "MACD Up" },
            1: { name: "MACD Down" },
          },
          valToIndex: {
            0: 0,
            1: 1,
          },
        },
      },
      styles: {
        diff: {
          title: "DIFF",
          histogramBase: 0,
          joinPoints: false,
        },
        dea: {
          title: "DEA",
          histogramBase: 0,
          joinPoints: false,
        },
        macd: {
          title: "MACD",
          histogramBase: 0,
          joinPoints: false,
        },
        buy: {
          title: "抄底",
          text: "抄底",
          size: "small",
          char: "",
        },
        sell: {
          title: "卖出",
          text: "卖出",
          size: "small",
          char: "",
        },
      },
      defaults: {
        styles: {
          diff: {
            linestyle: 0,
            linewidth: 1,
            plottype: 0,
            trackPrice: false,
            transparency: 0,
            visible: true,
            color: "#FFEB3B",
          },
          dea: {
            linestyle: 0,
            linewidth: 1,
            plottype: 0,
            trackPrice: false,
            transparency: 0,
            visible: true,
            color: "#2196F3",
          },
          macd: {
            linestyle: 0,
            linewidth: 2,
            plottype: 1,
            trackPrice: false,
            transparency: 0,
            visible: true,
            color: "#26A69A",
          },
          buy: {
            color: "#EF5350",
            textColor: "#FFFFFF",
            transparency: 0,
            visible: true,
            location: "Absolute",
            plottype: "chars",
          },
          sell: {
            color: "#26A69A",
            textColor: "#FFFFFF",
            transparency: 0,
            visible: true,
            location: "Absolute",
            plottype: "chars",
          },
        },
        palettes: {
          macdPalette: {
            colors: {
              0: { color: "#26A69A", width: 2, style: 0 },
              1: { color: "#EF5350", width: 2, style: 0 },
            },
          },
        },
        precision: 4,
        inputs: {
          fastLength: 12,
          slowLength: 26,
          signalLength: 9,
        },
      },
      inputs: [
        {
          id: "fastLength",
          name: "快线EMA长度 (S)",
          type: "integer",
          defval: 12,
          min: 1,
        },
        {
          id: "slowLength",
          name: "慢线EMA长度 (P)",
          type: "integer",
          defval: 26,
          min: 1,
        },
        {
          id: "signalLength",
          name: "信号线EMA长度 (M)",
          type: "integer",
          defval: 9,
          min: 1,
        },
      ],
    },
    constructor: function (this: {
      main: (context: PineContext, input: InputCallback) => (number | null)[];
    }) {
      this.main = function (context, input) {
        context.setMinimumAdditionalDepth?.(MAX_LOOKBACK);

        const fastLength = Math.max(1, Math.floor(input(0) || 12));
        const slowLength = Math.max(1, Math.floor(input(1) || 26));
        const signalLength = Math.max(1, Math.floor(input(2) || 9));

        const close = PineJS.Std.close(context);
        const closeSeries = context.new_unlimited_var(close);

        const emaFast = PineJS.Std.ema(closeSeries, fastLength, context);
        const emaSlow = PineJS.Std.ema(closeSeries, slowLength, context);
        const diff = emaFast - emaSlow;
        const diffSeries = context.new_unlimited_var(diff);
        const dea = PineJS.Std.ema(diffSeries, signalLength, context);
        const macd = (diff - dea) * 2;
        const macdSeries = context.new_unlimited_var(macd);

        const macdPrev = seriesAt(macdSeries, 1);
        const deadCross =
          !isNaNValue(macdPrev) && macdPrev >= 0 && !isNaNValue(macd) && macd < 0;
        const goldenCross =
          !isNaNValue(macdPrev) && macdPrev <= 0 && !isNaNValue(macd) && macd > 0;

        // These two series only carry the previous count. The value written
        // here is this bar's result, read back as get(1) on the next bar.
        const n1State = context.new_unlimited_var();
        const mm1State = context.new_unlimited_var();
        const n1 = cappedBarsSince(deadCross, n1State);
        const mm1 = cappedBarsSince(goldenCross, mm1State);
        n1State.set(n1);
        mm1State.set(mm1);

        const cc1State = context.new_unlimited_var();
        const cc1 = rollingExtreme(close, deadCross, cc1State.get(1), "lowest");
        cc1State.set(cc1);
        const cc1Series = context.new_unlimited_var(cc1);
        const cc2 = safeRefFloat(cc1Series, mm1 + 1);
        const cc2Series = context.new_unlimited_var(cc2);
        const cc3 = safeRefFloat(cc2Series, mm1 + 1);

        const difl1State = context.new_unlimited_var();
        const difl1 = rollingExtreme(diff, deadCross, difl1State.get(1), "lowest");
        difl1State.set(difl1);
        const difl1Series = context.new_unlimited_var(difl1);
        const difl2 = safeRefFloat(difl1Series, mm1 + 1);
        const difl2Series = context.new_unlimited_var(difl2);
        const difl3 = safeRefFloat(difl2Series, mm1 + 1);

        const ch1State = context.new_unlimited_var();
        const ch1 = rollingExtreme(close, goldenCross, ch1State.get(1), "highest");
        ch1State.set(ch1);
        const ch1Series = context.new_unlimited_var(ch1);
        const ch2 = safeRefFloat(ch1Series, n1 + 1);
        const ch2Series = context.new_unlimited_var(ch2);
        const ch3 = safeRefFloat(ch2Series, n1 + 1);

        const difh1State = context.new_unlimited_var();
        const difh1 = rollingExtreme(
          diff,
          goldenCross,
          difh1State.get(1),
          "highest",
        );
        difh1State.set(difh1);
        const difh1Series = context.new_unlimited_var(difh1);
        const difh2 = safeRefFloat(difh1Series, n1 + 1);
        const difh2Series = context.new_unlimited_var(difh2);
        const difh3 = safeRefFloat(difh2Series, n1 + 1);

        const diffPrev = seriesAt(diffSeries, 1);
        const macdColor = !isNaNValue(macd) && macd > 0 ? 0 : 1;

        const aaa =
          !isNaNValue(cc2) &&
          !isNaNValue(cc1) &&
          cc1 < cc2 &&
          !isNaNValue(difl2) &&
          !isNaNValue(difl1) &&
          difl1 > difl2 &&
          !isNaNValue(macdPrev) &&
          macdPrev < 0 &&
          !isNaNValue(diff) &&
          diff < 0;
        const bbb =
          !isNaNValue(cc3) &&
          !isNaNValue(cc1) &&
          cc1 < cc3 &&
          !isNaNValue(difl2) &&
          !isNaNValue(difl3) &&
          !isNaNValue(difl1) &&
          difl1 < difl2 &&
          difl1 > difl3 &&
          !isNaNValue(macdPrev) &&
          macdPrev < 0 &&
          !isNaNValue(diff) &&
          diff < 0;
        const ccc = (aaa || bbb) && !isNaNValue(diff) && diff < 0;
        const cccSeries = context.new_unlimited_var(boolNum(ccc));
        const cccPrev = isTrue(seriesAt(cccSeries, 1));
        const lll = !cccPrev && ccc;
        const lllSeries = context.new_unlimited_var(boolNum(lll));

        const aaaSeries = context.new_unlimited_var(boolNum(aaa));
        const bbbSeries = context.new_unlimited_var(boolNum(bbb));
        const xxx =
          (isTrue(seriesAt(aaaSeries, 1)) &&
            !isNaNValue(difl2) &&
            !isNaNValue(difl1) &&
            difl1 <= difl2 &&
            !isNaNValue(diff) &&
            !isNaNValue(dea) &&
            diff < dea) ||
          (isTrue(seriesAt(bbbSeries, 1)) &&
            !isNaNValue(difl3) &&
            !isNaNValue(difl1) &&
            difl1 <= difl3 &&
            !isNaNValue(diff) &&
            !isNaNValue(dea) &&
            diff < dea);

        const jjj =
          cccPrev &&
          !isNaNValue(diffPrev) &&
          !isNaNValue(diff) &&
          Math.abs(diffPrev) >= Math.abs(diff) * 1.01;
        const jjjSeries = context.new_unlimited_var(boolNum(jjj));
        const jjjPrev = isTrue(seriesAt(jjjSeries, 1));
        const blbl =
          jjjPrev &&
          ccc &&
          !isNaNValue(diffPrev) &&
          !isNaNValue(diff) &&
          Math.abs(diffPrev) * 1.01 <= Math.abs(diff);
        const dxdx = !jjjPrev && jjj;

        const jjjRef1 = safeRefBool(jjjSeries, mm1 + 1);
        const jjjRef2 = safeRefBool(jjjSeries, mm1);
        const jjjAgeState = context.new_unlimited_var();
        const barsSinceJjj = jjj
          ? 0
          : (() => {
              const previous = finite(jjjAgeState.get(1));
              return previous === null ? NaN : previous + 1;
            })();
        jjjAgeState.set(isNaNValue(barsSinceJjj) ? NaN : barsSinceJjj);
        const djgxx =
          ((!isNaNValue(cc2) && !isNaNValue(close) && close < cc2) ||
            (!isNaNValue(close) && !isNaNValue(cc1) && close < cc1)) &&
          (jjjRef1 || jjjRef2) &&
          !isTrue(seriesAt(lllSeries, 1)) &&
          (isNaNValue(barsSinceJjj) ? 100000 : barsSinceJjj) <= 23;
        const djgxxSeries = context.new_unlimited_var(boolNum(djgxx));
        const djxx =
          !(isTrue(seriesAt(djgxxSeries, 1)) || isTrue(seriesAt(djgxxSeries, 2))) &&
          djgxx;
        const dxx = (xxx || djxx) && !ccc;

        const zjdbl =
          !isNaNValue(ch2) &&
          !isNaNValue(ch1) &&
          ch1 > ch2 &&
          !isNaNValue(difh2) &&
          !isNaNValue(difh1) &&
          difh1 < difh2 &&
          !isNaNValue(macdPrev) &&
          macdPrev > 0 &&
          !isNaNValue(diff) &&
          diff > 0;
        const gxdbl =
          !isNaNValue(ch3) &&
          !isNaNValue(ch1) &&
          ch1 > ch3 &&
          !isNaNValue(difh2) &&
          !isNaNValue(difh3) &&
          !isNaNValue(difh1) &&
          difh1 > difh2 &&
          difh1 < difh3 &&
          !isNaNValue(macdPrev) &&
          macdPrev > 0 &&
          !isNaNValue(diff) &&
          diff > 0;
        const dbbl = (zjdbl || gxdbl) && !isNaNValue(diff) && diff > 0;
        const dbblSeries = context.new_unlimited_var(boolNum(dbbl));
        const dbl =
          !isTrue(seriesAt(dbblSeries, 1)) &&
          dbbl &&
          !isNaNValue(diff) &&
          !isNaNValue(dea) &&
          diff > dea;
        const dblSeries = context.new_unlimited_var(boolNum(dbl));

        const zjdblSeries = context.new_unlimited_var(boolNum(zjdbl));
        const gxdblSeries = context.new_unlimited_var(boolNum(gxdbl));
        const dblxs =
          (isTrue(seriesAt(zjdblSeries, 1)) &&
            !isNaNValue(difh2) &&
            !isNaNValue(difh1) &&
            difh1 >= difh2 &&
            !isNaNValue(diff) &&
            !isNaNValue(dea) &&
            diff > dea) ||
          (isTrue(seriesAt(gxdblSeries, 1)) &&
            !isNaNValue(difh3) &&
            !isNaNValue(difh1) &&
            difh1 >= difh3 &&
            !isNaNValue(diff) &&
            !isNaNValue(dea) &&
            diff > dea);

        const dbjg =
          isTrue(seriesAt(dbblSeries, 1)) &&
          !isNaNValue(diffPrev) &&
          !isNaNValue(diff) &&
          diffPrev >= diff * 1.01;
        const dbjgSeries = context.new_unlimited_var(boolNum(dbjg));
        const dbjgPrev = isTrue(seriesAt(dbjgSeries, 1));
        const dbjgxc = !dbjgPrev && dbjg;
        const dbjgbl =
          dbjgPrev &&
          dbbl &&
          !isNaNValue(diffPrev) &&
          !isNaNValue(diff) &&
          diffPrev * 1.01 <= diff;

        const dbjgRef1 = safeRefBool(dbjgSeries, n1 + 1);
        const dbjgRef2 = safeRefBool(dbjgSeries, n1);
        const dbjgAgeState = context.new_unlimited_var();
        const barsSinceDbjg = dbjg
          ? 0
          : (() => {
              const previous = finite(dbjgAgeState.get(1));
              return previous === null ? NaN : previous + 1;
            })();
        dbjgAgeState.set(isNaNValue(barsSinceDbjg) ? NaN : barsSinceDbjg);
        const zzzzz =
          ((!isNaNValue(ch2) && !isNaNValue(close) && close > ch2) ||
            (!isNaNValue(close) && !isNaNValue(ch1) && close > ch1)) &&
          (dbjgRef1 || dbjgRef2) &&
          !isTrue(seriesAt(dblSeries, 1)) &&
          (isNaNValue(barsSinceDbjg) ? 100000 : barsSinceDbjg) <= 22;
        const zzzzzSeries = context.new_unlimited_var(boolNum(zzzzz));
        const yyyyy =
          !(isTrue(seriesAt(zzzzzSeries, 1)) || isTrue(seriesAt(zzzzzSeries, 2))) &&
          zzzzz;
        const wwwww = (dblxs || yyyyy) && !dbbl;

        void blbl;
        void dxx;
        void dbjgbl;
        void wwwww;

        const buyMark = dxdx && !isNaNValue(diff) ? diff / 0.81 : NaN;
        const sellMark = dbjgxc && !isNaNValue(diff) ? diff * 1.21 : NaN;

        return [diff, dea, macd, macdColor, buyMark, sellMark];
      };
    },
  };
}
