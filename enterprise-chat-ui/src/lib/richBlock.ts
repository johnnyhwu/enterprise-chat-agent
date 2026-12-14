// Decide what a ```ag-chart / ```ag-grid fence should render as. Pure (unit-tested).

import { normalizeChart, parseLooseJson, type ChartSpec } from "./chart";
import { normalizeGrid, type GridSpec } from "./grid";
import type { Segment } from "./markdown";

export type RichSegment = Exclude<Segment, { kind: "md" }>;

export type RichResolution =
  | { state: "pending" }
  | { state: "chart"; spec: ChartSpec; incomplete: boolean }
  | { state: "grid"; spec: GridSpec; incomplete: boolean }
  | { state: "error"; kind: "chart" | "grid"; title: string; reason: string; incomplete: boolean };

function hasNoRows(parsed: unknown): boolean {
  if (Array.isArray(parsed)) return parsed.length === 0;
  if (!parsed || typeof parsed !== "object") return false;
  const o = parsed as Record<string, unknown>;
  const lists = ["data", "rowData", "rows"].map((k) => o[k]).filter(Array.isArray) as unknown[][];
  const series = Array.isArray(o.series) ? (o.series as Record<string, unknown>[]) : [];
  const seriesData = series.some((s) => s && typeof s === "object" && Array.isArray(s.data) && s.data.length > 0);
  return lists.length > 0 && lists.every((l) => l.length === 0) && !seriesData;
}

/**
 * - Still streaming and the fence hasn't closed yet → `pending` (shimmer).
 * - Otherwise always settle: render the chart/grid when the JSON is usable (even if the
 *   closing fence never arrived, e.g. a cancelled or max-token-truncated turn), or a calm
 *   error card with a reason. Never a forever-spinning placeholder.
 */
export function resolveRichBlock(seg: RichSegment, streaming: boolean): RichResolution {
  if (!seg.complete && streaming) return { state: "pending" };
  const incomplete = !seg.complete;
  const noun = seg.kind === "chart" ? "chart" : "table";
  const parsed = seg.body.trim() ? parseLooseJson(seg.body) : null;
  if (parsed !== null) {
    if (seg.kind === "chart") {
      const spec = normalizeChart(parsed);
      if (spec) return { state: "chart", spec, incomplete };
    } else {
      const spec = normalizeGrid(parsed);
      if (spec) return { state: "grid", spec, incomplete };
    }
  }
  const title = incomplete ? `Incomplete ${noun} output` : `Couldn't display this ${noun}`;
  const reason =
    parsed === null
      ? incomplete
        ? `The response ended before the ${noun} data was complete.`
        : `The ${noun} data isn't valid JSON.`
      : hasNoRows(parsed)
        ? "No data rows."
        : `The ${noun} data is in a format that can't be displayed.`;
  return { state: "error", kind: seg.kind, title, reason, incomplete };
}
