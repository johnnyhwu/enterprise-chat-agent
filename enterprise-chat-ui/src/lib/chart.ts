// Normalises AG-Charts-style ```ag-chart JSON into a renderer-friendly model.

/** A unit carried by formatted string values, e.g. `"$1,234"` → `{ prefix: "$" }`. */
export interface Unit {
  prefix: string;
  suffix: string;
}

export interface ChartSeries {
  key: string;
  name: string;
  type: "bar" | "line" | "area";
  stacked: boolean;
  values: (number | null)[];
  /** Unit shared by every formatted value of this series (tooltips). */
  unit?: Unit;
}

export interface ChartSpec {
  title: string;
  subtitle?: string;
  categories: string[];
  series: ChartSeries[];
  xLabel?: string;
  yLabel?: string;
  /** Unit shared by every visible series (axis ticks). */
  unit?: Unit;
}

type Raw = Record<string, unknown>;

export function parseLooseJson(text: string): unknown {
  try {
    return JSON.parse(text);
  } catch {
    const a = text.search(/[[{]/);
    const close = text.trimEnd().slice(-1);
    const b = text.lastIndexOf(close === "]" ? "]" : "}");
    if (a >= 0 && b > a) {
      try {
        return JSON.parse(text.slice(a, b + 1));
      } catch {
        return null;
      }
    }
    return null;
  }
}

const str = (v: unknown): string | undefined => (typeof v === "string" ? v : undefined);
const textOf = (v: unknown): string | undefined =>
  str(v) ?? (v && typeof v === "object" ? str((v as Raw).text) : undefined);

// Currency prefixes / unit suffixes we recognise on formatted numbers. Letters are only
// accepted from this list so that category labels like "Q3" or "FY2024" never parse as numbers.
const PREFIX_RE = "(?:NT\\$|US\\$|HK\\$|A\\$|C\\$|S\\$|R\\$|[$€£¥₩₹₫฿]|RMB|NTD|USD|EUR|JPY|TWD|CNY)?";
const SUFFIX_RE = "(?:%|‰|[€£¥₩₹元円]|NTD|USD|EUR|TWD|CNY|RMB)?";
const UNIT_NUM_RE = new RegExp(
  `^([-+−]?)\\s*(${PREFIX_RE})\\s*([-+−]?)(\\d{1,3}(?:,\\d{3})+(?:\\.\\d+)?|\\d+(?:\\.\\d+)?|\\.\\d+)\\s*(${SUFFIX_RE})$`,
  "i",
);

export interface UnitNumber {
  value: number;
  prefix: string;
  suffix: string;
}

/**
 * Parse a number that may carry thousands separators, a currency prefix and/or a unit
 * suffix: `"$1,234.50"`, `"-NT$12"`, `"12.5%"`, `"1,234"`, `" 42 "`. Returns null for
 * anything else (including labels such as `"Q3"`).
 */
export function parseUnitNumber(v: unknown): UnitNumber | null {
  if (typeof v === "number") return Number.isFinite(v) ? { value: v, prefix: "", suffix: "" } : null;
  if (typeof v !== "string") return null;
  const s = v.trim();
  if (!s) return null;
  if (/^[-+]?(\d+\.?\d*|\.\d+)(e[-+]?\d+)?$/i.test(s)) {
    const n = Number(s);
    return Number.isFinite(n) ? { value: n, prefix: "", suffix: "" } : null;
  }
  const m = UNIT_NUM_RE.exec(s);
  if (!m) return null;
  const neg = (m[1] === "-" || m[1] === "−") !== (m[3] === "-" || m[3] === "−");
  if (m[1] && m[3]) return null; // "-$-5"
  const n = Number(m[4].replace(/,/g, ""));
  if (!Number.isFinite(n)) return null;
  return { value: neg ? -n : n, prefix: m[2] ?? "", suffix: m[5] ?? "" };
}

function num(v: unknown): number | null {
  return parseUnitNumber(v)?.value ?? null;
}

/** The single unit shared by every unit-bearing value, or undefined when none / mixed. */
export function commonUnit(values: readonly unknown[]): Unit | undefined {
  let unit: Unit | undefined;
  for (const v of values) {
    const p = typeof v === "string" ? parseUnitNumber(v) : null;
    if (!p || (!p.prefix && !p.suffix)) continue;
    if (!unit) unit = { prefix: p.prefix, suffix: p.suffix };
    else if (unit.prefix !== p.prefix || unit.suffix !== p.suffix) return undefined;
  }
  return unit;
}

/** Shared unit across the given (visible) series, or undefined when none / mixed. */
export function visibleAxisUnit(series: readonly Pick<ChartSeries, "unit">[]): Unit | undefined {
  if (!series.length) return undefined;
  const first = series[0].unit;
  if (!first) return undefined;
  return series.every((s) => s.unit && s.unit.prefix === first.prefix && s.unit.suffix === first.suffix)
    ? { ...first }
    : undefined;
}

/** Format a value with its unit: `formatWithUnit(-1234.5, { prefix: "$" })` → `"-$1,234.5"`. */
export function formatWithUnit(v: number, unit?: Partial<Unit>, compact = false): string {
  const body = compact ? compactNumber(Math.abs(v)) : (+Math.abs(v).toFixed(4)).toLocaleString("en-US");
  return `${v < 0 ? "-" : ""}${unit?.prefix ?? ""}${body}${unit?.suffix ?? ""}`;
}

export function normalizeChart(input: unknown): ChartSpec | null {
  if (!input || typeof input !== "object") return null;
  const spec = input as Raw;
  const data = Array.isArray(spec.data) ? (spec.data as Raw[]).filter((d) => d && typeof d === "object") : [];
  const rawSeries = Array.isArray(spec.series) ? (spec.series as Raw[]) : [];
  const title = textOf(spec.title) ?? "Chart";
  const subtitle = textOf(spec.subtitle);

  let xKey: string | undefined = str(rawSeries[0]?.xKey);
  const seriesDefs: { yKey: string; name: string; type: ChartSeries["type"]; stacked: boolean; data?: Raw[] }[] = [];

  for (const s of rawSeries) {
    if (!s || typeof s !== "object") continue;
    const yKey = str(s.yKey);
    xKey = xKey ?? str(s.xKey);
    if (!yKey) continue;
    const rawType = str(s.type);
    const type: ChartSeries["type"] = rawType === "area" ? "area" : rawType === "line" ? "line" : "bar";
    seriesDefs.push({
      yKey,
      name: str(s.yName) ?? str(s.title) ?? yKey,
      type,
      stacked: s.stacked === true || s.stackGroup !== undefined,
      data: Array.isArray(s.data) ? (s.data as Raw[]) : undefined,
    });
  }

  if (!data.length && !seriesDefs.some((s) => s.data?.length)) return null;
  const sample = data[0] ?? seriesDefs.find((s) => s.data?.length)?.data?.[0] ?? {};
  if (!xKey) xKey = Object.keys(sample).find((k) => num(sample[k]) === null) ?? Object.keys(sample)[0];
  if (!xKey) return null;
  if (!seriesDefs.length) {
    for (const k of Object.keys(sample)) {
      if (k !== xKey && num(sample[k]) !== null) seriesDefs.push({ yKey: k, name: k, type: "bar", stacked: false });
    }
  }
  if (!seriesDefs.length) return null;

  const categories: string[] = [];
  const index = new Map<string, number>();
  const rowsFor = (s: (typeof seriesDefs)[number]) => s.data ?? data;
  for (const s of seriesDefs) {
    for (const row of rowsFor(s)) {
      const c = String(row[xKey] ?? "");
      if (!index.has(c)) {
        index.set(c, categories.length);
        categories.push(c);
      }
    }
  }
  const series: ChartSeries[] = seriesDefs.map((s, i) => {
    const values: (number | null)[] = categories.map(() => null);
    for (const row of rowsFor(s)) values[index.get(String(row[xKey!] ?? ""))!] = num(row[s.yKey]);
    const unit = commonUnit(rowsFor(s).map((row) => row[s.yKey]));
    return { key: `${s.yKey}-${i}`, name: s.name, type: s.type, stacked: s.stacked, values, ...(unit ? { unit } : {}) };
  });
  if (!series.some((s) => s.values.some((v) => v !== null))) return null;

  const unit = visibleAxisUnit(series);

  const axes = Array.isArray(spec.axes) ? (spec.axes as Raw[]) : [];
  const axisTitle = (pos: string[]) => textOf(axes.find((a) => pos.includes(String(a.position)))?.title);
  return {
    title,
    subtitle,
    categories,
    series,
    xLabel: axisTitle(["bottom", "top"]),
    yLabel: axisTitle(["left", "right"]),
    ...(unit ? { unit } : {}),
  };
}

// ------------------------------------------------------------------ axis label layout

// CJK ideographs/kana/hangul and full-width forms render ~1em wide; Latin ~0.58em.
const WIDE_CHAR = /[\u1100-\u115f\u2e80-\ua4cf\uac00-\ud7a3\uf900-\ufaff\ufe30-\ufe4f\uff00-\uff60\uffe0-\uffe6]/;

/** Estimated rendered width (px) of `text` at `fontPx`, CJK-aware. */
export function textWidth(text: string, fontPx = 11): number {
  let w = 0;
  for (const ch of text) w += WIDE_CHAR.test(ch) ? fontPx : /[A-Z0-9%$#@WM]/.test(ch) ? fontPx * 0.66 : fontPx * 0.56;
  return w;
}

/** Truncate `text` (adding "…") so its estimated width fits `maxPx`. */
export function truncateToWidth(text: string, maxPx: number, fontPx = 11): string {
  if (textWidth(text, fontPx) <= maxPx) return text;
  const ell = textWidth("…", fontPx);
  let out = "";
  let w = 0;
  for (const ch of text) {
    const cw = textWidth(ch, fontPx);
    if (w + cw + ell > maxPx) break;
    out += ch;
    w += cw;
  }
  return out ? `${out}…` : "…";
}

export interface XAxisLayout {
  /** Draw every Nth label. */
  every: number;
  /** Labels are rotated -35° (end-anchored). */
  rotate: boolean;
  /** Max label width (px) before truncation. */
  maxW: number;
  /** Bottom margin needed for the labels. */
  bottom: number;
}

const ROT_SIN = Math.sin((35 * Math.PI) / 180);
const MAX_FLAT_LABEL = 160;
const MAX_ROT_LABEL = 110;

/** Choose spacing / rotation / truncation for category labels in an `innerWidth` plot. */
export function xAxisLayout(categories: readonly string[], innerWidth: number, fontPx = 11): XAxisLayout {
  const n = Math.max(1, categories.length);
  const band = Math.max(1, innerWidth) / n;
  const widest = Math.max(0, ...categories.map((c) => textWidth(c, fontPx)));
  const gap = 12;
  if (widest + gap <= band) return { every: 1, rotate: false, maxW: Math.max(8, band - 4), bottom: 28 };
  // Flat labels still fit if we skip a few and the widest label is short enough.
  const flatEvery = Math.ceil((Math.min(widest, MAX_FLAT_LABEL) + gap) / band);
  if (widest <= 64 && flatEvery <= 3) return { every: flatEvery, rotate: false, maxW: band * flatEvery - 8, bottom: 28 };
  // Rotated: each label needs roughly one line-height of horizontal room.
  const every = Math.max(1, Math.ceil((fontPx * 1.7) / band));
  const maxW = Math.min(widest, MAX_ROT_LABEL);
  return { every, rotate: true, maxW, bottom: Math.round(16 + maxW * ROT_SIN + fontPx) };
}

// ------------------------------------------------------------------ tooltip placement

/**
 * Left offset (px, relative to the plot container) for a tooltip of width `tipW` anchored
 * at `anchorX`: prefer the right side of the anchor, flip left when it would overflow, and
 * always clamp inside `[0, containerW - tipW]`.
 */
export function clampTooltipLeft(anchorX: number, tipW: number, containerW: number, gap = 12): number {
  const maxLeft = Math.max(0, containerW - tipW);
  let left = anchorX + gap;
  if (left + tipW > containerW) left = anchorX - gap - tipW;
  return Math.min(maxLeft, Math.max(0, left));
}

/** One sentence summary for screen readers: `"Q3: Revenue $1.2M, Cost $800K"`. */
export function describePoint(spec: ChartSpec, index: number, hidden: ReadonlySet<string> = new Set()): string {
  const parts = spec.series
    .filter((s) => !hidden.has(s.key))
    .map((s) => {
      const v = s.values[index];
      return `${s.name} ${v === null || v === undefined ? "no data" : formatWithUnit(v, s.unit ?? spec.unit)}`;
    });
  return `${spec.categories[index] ?? ""}: ${parts.join(", ")}`;
}

/** "Nice" axis ticks for a [min,max] domain. */
export function niceTicks(min: number, max: number, count = 5): number[] {
  if (min === max) {
    max = min === 0 ? 1 : min * 1.2;
    if (min > 0) min = 0;
  }
  const span = max - min;
  const step0 = span / Math.max(1, count);
  const mag = 10 ** Math.floor(Math.log10(step0));
  const norm = step0 / mag;
  const step = (norm >= 5 ? 10 : norm >= 2 ? 5 : norm >= 1 ? 2 : 1) * mag;
  const lo = Math.floor(min / step) * step;
  const hi = Math.ceil(max / step) * step;
  const ticks: number[] = [];
  for (let v = lo; v <= hi + step / 2; v += step) ticks.push(Number(v.toPrecision(12)));
  return ticks;
}

export function compactNumber(v: number): string {
  const a = Math.abs(v);
  if (a >= 1e9) return `${+(v / 1e9).toFixed(1)}B`;
  if (a >= 1e6) return `${+(v / 1e6).toFixed(1)}M`;
  if (a >= 1e4) return `${+(v / 1e3).toFixed(1)}K`;
  return Number.isInteger(v) ? v.toLocaleString() : (+v.toFixed(2)).toLocaleString();
}
