/**
 * 神奇九转 (TD9) 前端叠加层:
 * 基于 td9-bsp.ts 采集的 K 线,按 aio.txt 的规则计算并用文字 shape 画出 1-9。
 */
import { getTd9Bars, type Td9Bar } from "./td9-bsp";

// ===================== 可调参数 =====================
/** 最后一根 K 线上,计数 >= 该值就开始显示 1..当前计数(Pine 原版是 5,这里是 3) */
export const TD9_MIN_PARTIAL = 3;
/** 数字离 K 线的距离 = 近期平均波幅 × 该系数(上升在最高价上方,下降在最低价下方) */
export const TD9_GAP_FACTOR = 0.45;
/** 数字字号 */
export const TD9_FONT_SIZE = 16;
/** 计算平均波幅用的 K 线根数 */
const TD9_RANGE_LOOKBACK = 14;
const TD9_COMPARE_BARS = 4;

const TD9_PURPLE = "#FF00FF";
const TD9_GREEN = "#4CAF50"; // = Pine 的 color.green

export type Td9Mark = {
  key: string;
  time: number;
  price: number;
  text: string;
  color: string;
};

function markColor(side: "up" | "dn", digit: number): string {
  if (side === "up") return digit === 9 ? TD9_GREEN : TD9_PURPLE;
  return digit === 9 ? TD9_PURPLE : TD9_GREEN;
}

export function buildTd9Marks(bars: Td9Bar[]): Td9Mark[] {
  const n = bars.length;
  if (n === 0) return [];

  // 滚动平均波幅,用来决定数字离 K 线的距离
  const avgRange: number[] = new Array(n).fill(0);
  let sum = 0;
  for (let i = 0; i < n; i++) {
    sum += Math.max(0, bars[i].high - bars[i].low);
    if (i >= TD9_RANGE_LOOKBACK) {
      sum -= Math.max(0, bars[i - TD9_RANGE_LOOKBACK].high - bars[i - TD9_RANGE_LOOKBACK].low);
    }
    avgRange[i] = sum / Math.min(i + 1, TD9_RANGE_LOOKBACK);
  }

  const marks = new Map<string, Td9Mark>();
  const put = (index: number, side: "up" | "dn", digit: number) => {
    const bar = bars[index];
    if (!bar) return;
    const gap = Math.max(avgRange[index] * TD9_GAP_FACTOR, bar.close * 1e-4);
    const price = side === "up" ? bar.high + gap : bar.low - gap;
    const key = `${bar.time}:${side}`;
    marks.set(key, {
      key,
      time: bar.time,
      price,
      text: String(digit),
      color: markColor(side, digit),
    });
  };

  let up = 0;
  let dn = 0;
  for (let i = 0; i < n; i++) {
    if (i >= TD9_COMPARE_BARS) {
      const ref = bars[i - TD9_COMPARE_BARS].close;
      if (bars[i].close > ref) {
        up += 1;
        dn = 0;
      } else if (bars[i].close < ref) {
        dn += 1;
        up = 0;
      } else {
        up = 0;
        dn = 0;
      }
    }

    // 计数到 9:往回补画 1-9
    if (up === 9) for (let k = 0; k < 9; k++) put(i - 8 + k, "up", k + 1);
    if (dn === 9) for (let k = 0; k < 9; k++) put(i - 8 + k, "dn", k + 1);

    // 最后一根 K 线:计数在 [TD9_MIN_PARTIAL, 8] 时补画 1..当前计数
    if (i === n - 1) {
      if (up >= TD9_MIN_PARTIAL && up < 9) {
        for (let k = 0; k < up; k++) put(i - (up - 1) + k, "up", k + 1);
      }
      if (dn >= TD9_MIN_PARTIAL && dn < 9) {
        for (let k = 0; k < dn; k++) put(i - (dn - 1) + k, "dn", k + 1);
      }
    }
  }

  return Array.from(marks.values());
}

// ===================== shape 同步 =====================
export type Td9ChartApi = {
  createShape: (
    point: { time: number; price: number },
    options: Record<string, unknown>,
  ) => unknown;
  removeEntity: (id: never, options?: Record<string, unknown>) => void;
};

export type Td9ShapeMap = Map<string, { id: unknown; sig: string }>;

function removeShape(chart: Td9ChartApi, id: unknown): void {
  try {
    chart.removeEntity(id as never);
  } catch {
    // 图表上已经不存在了,忽略
  }
}

export function clearTd9Shapes(chart: Td9ChartApi, shapes: Td9ShapeMap): void {
  for (const { id } of shapes.values()) removeShape(chart, id);
  shapes.clear();
}

/** 只保留可视区间内的数字;已存在且没变的不动,变了的删掉重画。 */
export async function syncTd9Shapes(
  chart: Td9ChartApi,
  shapes: Td9ShapeMap,
  range: { from: number; to: number } | null,
): Promise<void> {
  const all = buildTd9Marks(getTd9Bars());
  const margin = range ? (range.to - range.from) * 0.1 : 0;
  const desired = new Map<string, Td9Mark>();
  for (const m of all) {
    if (range && (m.time < range.from - margin || m.time > range.to + margin)) continue;
    desired.set(m.key, m);
  }

  for (const [key, entry] of Array.from(shapes.entries())) {
    const want = desired.get(key);
    const sig = want ? `${want.text}|${want.price}|${want.color}` : "";
    if (!want || entry.sig !== sig) {
      removeShape(chart, entry.id);
      shapes.delete(key);
    }
  }

  for (const m of desired.values()) {
    if (shapes.has(m.key)) continue;
    const id = await Promise.resolve(
      chart.createShape(
        { time: m.time, price: m.price },
        {
          shape: "text",
          text: m.text,
          lock: true,
          disableSelection: true,
          disableSave: true,
          disableUndo: true,
          showInObjectsTree: false,
          zOrder: "top",
          overrides: {
            color: m.color,
            fontsize: TD9_FONT_SIZE,
            bold: true,
            drawBorder: false,
          },
        },
      ),
    );
    shapes.set(m.key, { id, sig: `${m.text}|${m.price}|${m.color}` });
  }
}
