/**
 * Persist the user's last chart preferences in localStorage.
 *
 * We deliberately store the symbol, resolution and a study template instead
 * of the whole serialized layout. The low-level layout blob (`saved_data`)
 * is tied to the library's internal schema and, when replayed on its own,
 * can leave the chart without `panes` and crash on startup. A study template
 * is the documented, stable way to restore indicators (including custom ones
 * such as MRMC and their inputs) across visits.
 */

/** v2 key. The v1 key held full layouts and is intentionally not read. */
export const CHART_PREFS_STORAGE_KEY = "tv-chan.chart-prefs.v2";

/** Old full-layout key; removed on sight to stop it crashing old sessions. */
const LEGACY_LAYOUT_STORAGE_KEY = "tv-chan.chart-layout.v1";

export type StoredChartPrefs = {
  version: 2;
  symbol: string;
  resolution: string;
  /** Study template returned by `chart.createStudyTemplate()`. */
  studyTemplate: object | null;
  updatedAt: number;
};

export function readChartPrefs(): StoredChartPrefs | null {
  if (typeof window === "undefined") return null;

  // Drop the old layout blob so it can never be fed back into the library.
  try {
    window.localStorage.removeItem(LEGACY_LAYOUT_STORAGE_KEY);
  } catch {
    // Ignore: storage may be disabled.
  }

  try {
    const raw = window.localStorage.getItem(CHART_PREFS_STORAGE_KEY);
    if (!raw) return null;

    const parsed = JSON.parse(raw) as Partial<StoredChartPrefs>;
    if (
      typeof parsed.symbol !== "string" ||
      typeof parsed.resolution !== "string"
    ) {
      return null;
    }

    return {
      version: 2,
      symbol: parsed.symbol,
      resolution: parsed.resolution,
      studyTemplate:
        parsed.studyTemplate && typeof parsed.studyTemplate === "object"
          ? parsed.studyTemplate
          : null,
      updatedAt:
        typeof parsed.updatedAt === "number" ? parsed.updatedAt : 0,
    };
  } catch (error) {
    console.warn("[ChartPrefs] failed to read saved prefs", error);
    return null;
  }
}

export function writeChartPrefs(prefs: StoredChartPrefs): void {
  try {
    window.localStorage.setItem(
      CHART_PREFS_STORAGE_KEY,
      JSON.stringify(prefs),
    );
  } catch (error) {
    console.warn("[ChartPrefs] failed to save prefs", error);
  }
}

export function clearChartPrefs(): void {
  try {
    window.localStorage.removeItem(CHART_PREFS_STORAGE_KEY);
    window.localStorage.removeItem(LEGACY_LAYOUT_STORAGE_KEY);
  } catch {
    // Ignore.
  }
}
