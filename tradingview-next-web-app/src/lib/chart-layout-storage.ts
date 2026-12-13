/**
 * Persist the last chart layout in localStorage.
 *
 * TradingView serializes the whole chart (symbol, resolution, studies and
 * their inputs) into one content blob. We only keep a single "last layout"
 * record, so the next visit reopens exactly what was on screen.
 */

export const CHART_LAYOUT_STORAGE_KEY = "tv-chan.chart-layout.v1";

export const LAST_LAYOUT_ID = "last";
export const LAST_LAYOUT_NAME = "Last layout";

export type StoredChartLayout = {
  id: string;
  name: string;
  symbol: string;
  resolution: string;
  content: string;
  timestamp: number;
};

export function readStoredLayout(): StoredChartLayout | null {
  if (typeof window === "undefined") return null;

  try {
    const raw = window.localStorage.getItem(CHART_LAYOUT_STORAGE_KEY);
    if (!raw) return null;

    const parsed = JSON.parse(raw) as Partial<StoredChartLayout>;
    if (
      typeof parsed.content !== "string" ||
      parsed.content.length === 0 ||
      typeof parsed.symbol !== "string" ||
      typeof parsed.resolution !== "string"
    ) {
      return null;
    }

    return {
      id: LAST_LAYOUT_ID,
      name: LAST_LAYOUT_NAME,
      symbol: parsed.symbol,
      resolution: parsed.resolution,
      content: parsed.content,
      timestamp: typeof parsed.timestamp === "number" ? parsed.timestamp : 0,
    };
  } catch (error) {
    console.warn("[ChartLayout] failed to read saved layout", error);
    return null;
  }
}

export function writeStoredLayout(layout: StoredChartLayout): void {
  window.localStorage.setItem(CHART_LAYOUT_STORAGE_KEY, JSON.stringify(layout));
}

export function removeStoredLayout(): void {
  window.localStorage.removeItem(CHART_LAYOUT_STORAGE_KEY);
}

/**
 * Parse the content blob the library hands back from `widget.save()`.
 * It is either a JSON string or an already-parsed object.
 */
export function parseLayoutState(content: string): object | null {
  try {
    const parsed = JSON.parse(content) as unknown;
    if (parsed && typeof parsed === "object") return parsed;
  } catch (error) {
    console.warn("[ChartLayout] saved content is not valid JSON", error);
  }
  return null;
}
