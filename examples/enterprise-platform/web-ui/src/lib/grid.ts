// Pure data helpers for ```ag-grid blocks, chart table views and CSV previews.

import { parseUnitNumber } from "./chart";

export interface GridColumn {
  field: string;
  header: string;
}

export interface GridSpec {
  title?: string;
  columns: GridColumn[];
  rows: Record<string, unknown>[];
}

type Raw = Record<string, unknown>;

/** Accepts AG-Grid style `{columnDefs, rowData}` (or `{columns, rows}` / a bare array). */
export function normalizeGrid(input: unknown): GridSpec | null {
  if (!input) return null;
  let rows: Raw[] = [];
  let defs: Raw[] = [];
  let title: string | undefined;
  if (Array.isArray(input)) rows = input as Raw[];
  else if (typeof input === "object") {
    const o = input as Raw;
    rows = (Array.isArray(o.rowData) ? o.rowData : Array.isArray(o.rows) ? o.rows : Array.isArray(o.data) ? o.data : []) as Raw[];
    defs = (Array.isArray(o.columnDefs) ? o.columnDefs : Array.isArray(o.columns) ? o.columns : []) as Raw[];
    const t = o.title;
    title = typeof t === "string" ? t : t && typeof t === "object" && typeof (t as Raw).text === "string" ? ((t as Raw).text as string) : undefined;
  }
  rows = rows.filter((r) => r && typeof r === "object");
  let columns = defs
    .map((d) =>
      typeof d === "string"
        ? { field: d, header: d }
        : d && typeof d === "object"
          ? { field: String(d.field ?? ""), header: String(d.headerName ?? d.field ?? "") }
          : { field: "", header: "" },
    )
    .filter((c) => c.field)
    // Duplicate `field`s would render the same values twice under duplicate React keys: keep the first.
    .filter((c, i, all) => all.findIndex((o) => o.field === c.field) === i);
  if (!columns.length && rows.length) columns = Object.keys(rows[0]).map((k) => ({ field: k, header: k }));
  if (!columns.length) return null;
  return { title, columns, rows };
}

// ------------------------------------------------------------------ numbers & sorting

/** Numeric value of a cell, understanding `"$1,234.50"`, `"12.5%"`, `"1,234"`. */
export function cellNumber(v: unknown): number | null {
  return parseUnitNumber(v)?.value ?? null;
}

const isBlank = (v: unknown) => v === null || v === undefined || (typeof v === "string" && v.trim() === "");

/** A column is numeric when every non-blank sampled cell parses as a (formatted) number. */
export function isNumericColumn(rows: readonly Record<string, unknown>[], field: string, sample = 50): boolean {
  let seen = 0;
  for (const r of rows.slice(0, sample)) {
    const v = r[field];
    if (isBlank(v)) continue;
    if (cellNumber(v) === null) return false;
    seen++;
  }
  return seen > 0;
}

/** Sort comparator: blanks last, formatted numbers numerically, text naturally. */
export function compareCells(a: unknown, b: unknown): number {
  if (a === b) return 0;
  if (isBlank(a)) return isBlank(b) ? 0 : 1;
  if (isBlank(b)) return -1;
  const na = cellNumber(a);
  const nb = cellNumber(b);
  if (na !== null && nb !== null) return na - nb;
  return String(a).localeCompare(String(b), undefined, { numeric: true, sensitivity: "base" });
}

export const formatCell = (v: unknown): string =>
  v === null || v === undefined ? "" : typeof v === "number" ? v.toLocaleString() : typeof v === "object" ? JSON.stringify(v) : String(v);

/** Case-insensitive substring filter across the given columns. */
export function filterRows<T extends Record<string, unknown>>(rows: readonly T[], fields: readonly string[], query: string): T[] {
  const q = query.trim().toLowerCase();
  if (!q) return rows as T[];
  return rows.filter((r) => fields.some((f) => formatCell(r[f]).toLowerCase().includes(q)));
}

export interface HighlightSegment {
  text: string;
  match: boolean;
}

/** Split `text` into alternating non-matching and case-insensitive matching segments for `query`. */
export function splitHighlight(text: string, query: string): HighlightSegment[] {
  const q = query.trim();
  if (!q || !text) return text ? [{ text, match: false }] : [];
  const lower = text.toLowerCase();
  const needle = q.toLowerCase();
  const out: HighlightSegment[] = [];
  let pos = 0;
  while (pos < text.length) {
    const idx = lower.indexOf(needle, pos);
    if (idx < 0) {
      out.push({ text: text.slice(pos), match: false });
      break;
    }
    if (idx > pos) out.push({ text: text.slice(pos, idx), match: false });
    out.push({ text: text.slice(idx, idx + needle.length), match: true });
    pos = idx + needle.length;
  }
  return out;
}

// ------------------------------------------------------------------ pagination

export const PAGE_SIZE = 50;

export interface PageInfo {
  page: number;
  pages: number;
  start: number;
  end: number;
  total: number;
}

/** Clamp `page` and compute the [start, end) slice for `total` rows. */
export function pageInfo(total: number, page: number, size = PAGE_SIZE): PageInfo {
  const pages = Math.max(1, Math.ceil(total / Math.max(1, size)));
  const p = Math.min(Math.max(0, Math.floor(page) || 0), pages - 1);
  const start = p * size;
  return { page: p, pages, start, end: Math.min(total, start + size), total };
}

/** "1–50 of 5,000" */
export function rangeLabel({ start, end, total }: PageInfo): string {
  if (!total) return "0 rows";
  return `${(start + 1).toLocaleString("en-US")}–${end.toLocaleString("en-US")} of ${total.toLocaleString("en-US")}`;
}

/** Empty-state copy: a table without data vs a filter that matched nothing. */
export function emptyMessage(totalRows: number, query: string): string {
  return totalRows === 0 ? "No rows" : query.trim() ? "No matching rows" : "No rows";
}

// ------------------------------------------------------------------ CSV export

/**
 * Filesystem-safe CSV filename that keeps Unicode (CJK) titles intact: only characters
 * that are invalid on Windows/macOS (and whitespace runs) are replaced.
 */
export function csvFilename(title: string | undefined | null, fallback = "data"): string {
  const base = (title ?? "")
    .normalize("NFC")
    // eslint-disable-next-line no-control-regex
    .replace(/[\\/:*?"<>|\s\u0000-\u001f\u007f]+/g, "_")
    .replace(/^[._]+|[._]+$/g, "");
  const cut = [...base].slice(0, 80).join("");
  return `${cut || fallback}.csv`;
}
