import { useEffect, useMemo, useState } from "react";
import clsx from "clsx";
import {
  ArrowDown,
  ArrowUp,
  ChevronLeft,
  ChevronRight,
  ChevronsLeft,
  ChevronsRight,
  ChevronsUpDown,
  Download,
  Search,
  Table2,
  X,
} from "lucide-react";
import { saveBlob } from "@/api/client";
import { toCsvMatrix } from "@/lib/format";
import {
  compareCells,
  csvFilename,
  emptyMessage,
  filterRows,
  formatCell,
  isNumericColumn,
  pageInfo,
  PAGE_SIZE,
  rangeLabel,
  splitHighlight,
  type GridColumn,
  type GridSpec,
} from "@/lib/grid";
import { isPlainEscape } from "@/lib/keys";

export { normalizeGrid, type GridSpec } from "@/lib/grid";

/** Build a formula-safe CSV string by column position. */
export function gridCsv(columns: readonly GridColumn[], rows: readonly Record<string, unknown>[]): string {
  // Positional (never keyed by header label): duplicate headers keep their own column values.
  return toCsvMatrix(
    columns.map((c) => c.header),
    rows.map((r) => columns.map((c) => r[c.field])),
  );
}

/** Download rows as a formula-safe CSV with a Unicode-preserving filename. */
export function exportCsv(title: string | undefined, columns: GridColumn[], rows: Record<string, unknown>[]): void {
  const csv = gridCsv(columns, rows);
  // BOM so Excel opens UTF-8 (CJK) content correctly.
  saveBlob(new Blob(["﻿" + csv], { type: "text/csv;charset=utf-8" }), csvFilename(title));
}

interface TableProps {
  columns: string[] | GridColumn[];
  /** Rows to display (already filtered by the caller). */
  rows: Record<string, unknown>[];
  /** Total rows before filtering (empty-state copy); defaults to `rows.length`. */
  totalRows?: number;
  /** Active filter text (empty-state copy). */
  query?: string;
  maxHeight?: number;
  pageSize?: number;
}

/** Sortable, paginated table used by grids, chart table views and CSV previews. */
export function DataTable({ columns, rows, totalRows, query = "", maxHeight = 360, pageSize = PAGE_SIZE }: TableProps) {
  const cols = useMemo(() => columns.map((c) => (typeof c === "string" ? { field: c, header: c } : c)), [columns]);
  const [sort, setSort] = useState<{ key: string; dir: 1 | -1 } | null>(null);
  const [page, setPage] = useState(0);

  const view = useMemo(
    () => (sort ? [...rows].sort((a, b) => compareCells(a[sort.key], b[sort.key]) * sort.dir) : rows),
    [rows, sort],
  );
  const numeric = useMemo(() => Object.fromEntries(cols.map((c) => [c.field, isNumericColumn(rows, c.field)])), [rows, cols]);

  // New data / filter / sort → back to the first page.
  useEffect(() => setPage(0), [rows, sort]);
  const info = pageInfo(view.length, page, pageSize);
  const visible = view.slice(info.start, info.end);

  const cycle = (key: string) => setSort((s) => (!s || s.key !== key ? { key, dir: 1 } : s.dir === 1 ? { key, dir: -1 } : null));
  const trimmedQuery = query.trim();

  return (
    <div>
      <div className="overflow-auto rounded-lg border border-line" style={{ maxHeight }}>
        <table className="w-full border-collapse text-sm">
          <thead className="sticky top-0 z-[2] bg-panel">
            <tr>
              {cols.map((c, ci) => {
                const activeSort = sort?.key === c.field;
                return (
                  <th
                    key={`${ci}:${c.field}`}
                    scope="col"
                    aria-sort={activeSort ? (sort.dir === 1 ? "ascending" : "descending") : "none"}
                    className={clsx(
                      "whitespace-nowrap border-b border-line bg-panel px-3 py-2 font-semibold",
                      activeSort ? "text-fg" : "text-muted",
                      numeric[c.field] ? "text-right" : "text-left",
                      ci === 0 && "sticky left-0 z-[1]",
                      ci === 0 && cols.length > 1 && "border-r border-line/60",
                    )}
                  >
                    <button
                      type="button"
                      onClick={() => cycle(c.field)}
                      className="inline-flex items-center gap-1 rounded hover:text-fg"
                    >
                      {c.header}
                      {activeSort ? (
                        sort.dir === 1 ? (
                          <ArrowUp className="h-3 w-3 text-accent" />
                        ) : (
                          <ArrowDown className="h-3 w-3 text-accent" />
                        )
                      ) : (
                        <ChevronsUpDown className="h-3 w-3 opacity-40" />
                      )}
                    </button>
                  </th>
                );
              })}
            </tr>
          </thead>
          <tbody>
            {visible.map((r, i) => (
              <tr key={info.start + i} className="group/row">
                {cols.map((c, ci) => {
                  const text = formatCell(r[c.field]);
                  return (
                    <td
                      key={`${ci}:${c.field}`}
                      className={clsx(
                        "border-b border-line/70 px-3 py-1.5 text-fg group-hover/row:bg-hover",
                        numeric[c.field] ? "whitespace-nowrap text-right tabular-nums" : "text-left",
                        ci === 0 && "sticky left-0 z-[1] bg-elev",
                        ci === 0 && cols.length > 1 && "border-r border-line/60",
                      )}
                    >
                      {trimmedQuery
                        ? splitHighlight(text, trimmedQuery).map((seg, si) =>
                            seg.match ? (
                              <mark key={si} className="rounded-sm bg-accent/20 px-0.5 text-fg">
                                {seg.text}
                              </mark>
                            ) : (
                              <span key={si}>{seg.text}</span>
                            ),
                          )
                        : text}
                    </td>
                  );
                })}
              </tr>
            ))}
            {!view.length && (
              <tr>
                <td colSpan={cols.length} className="px-3 py-6 text-center text-subtle">
                  {emptyMessage(totalRows ?? rows.length, query)}
                </td>
              </tr>
            )}
          </tbody>
        </table>
      </div>
      {info.pages > 1 && (
        <div className="mt-2 flex items-center justify-end gap-1.5 text-xs text-subtle" role="navigation" aria-label="Table pages">
          <span className="mr-1 tabular-nums" aria-live="polite">
            {rangeLabel(info)}
          </span>
          {info.pages > 2 && (
            <button
              type="button"
              className="icon-btn h-6 w-6"
              onClick={() => setPage(0)}
              disabled={info.page === 0}
              aria-label="First page"
              title="First page"
            >
              <ChevronsLeft className="h-3.5 w-3.5" />
            </button>
          )}
          <button
            type="button"
            className="icon-btn h-6 w-6"
            onClick={() => setPage(info.page - 1)}
            disabled={info.page === 0}
            aria-label="Previous page"
            title="Previous page"
          >
            <ChevronLeft className="h-3.5 w-3.5" />
          </button>
          <span className="px-1 tabular-nums text-muted">
            Page {info.page + 1} / {info.pages}
          </span>
          <button
            type="button"
            className="icon-btn h-6 w-6"
            onClick={() => setPage(info.page + 1)}
            disabled={info.page >= info.pages - 1}
            aria-label="Next page"
            title="Next page"
          >
            <ChevronRight className="h-3.5 w-3.5" />
          </button>
          {info.pages > 2 && (
            <button
              type="button"
              className="icon-btn h-6 w-6"
              onClick={() => setPage(info.pages - 1)}
              disabled={info.page >= info.pages - 1}
              aria-label="Last page"
              title="Last page"
            >
              <ChevronsRight className="h-3.5 w-3.5" />
            </button>
          )}
        </div>
      )}
    </div>
  );
}

/** Searchable + sortable + paginated + CSV-exportable data grid card for ```ag-grid blocks. */
export function GridCard({ spec, bare = false }: { spec: GridSpec; bare?: boolean }) {
  const [filter, setFilter] = useState("");
  const fields = useMemo(() => spec.columns.map((c) => c.field), [spec.columns]);
  const filtered = useMemo(() => filterRows(spec.rows, fields, filter), [spec.rows, fields, filter]);
  const total = spec.rows.length;
  return (
    <div className={clsx("not-prose my-4", !bare && "card p-3")}>
      <div className="mb-2 flex flex-wrap items-center gap-2">
        <div className="flex min-w-0 items-center gap-2 text-ui font-semibold text-fg">
          <Table2 className="h-4 w-4 text-subtle" />
          <span className="truncate">{spec.title ?? "Data"}</span>
        </div>
        <div className="ml-auto flex items-center gap-2">
          {total > 0 && (
            <label className="flex h-7 items-center gap-1.5 rounded-lg border border-line bg-bg px-2 text-xs text-muted focus-within:border-accent/60">
              <Search className="h-3.5 w-3.5 shrink-0" />
              <input
                value={filter}
                onChange={(e) => setFilter(e.target.value)}
                onKeyDown={(e) => {
                  if (filter && isPlainEscape(e)) {
                    e.preventDefault();
                    e.stopPropagation();
                    setFilter("");
                  }
                }}
                placeholder="Search rows"
                aria-label="Search rows"
                className="w-32 bg-transparent text-fg outline-none placeholder:text-subtle"
              />
              {filter && (
                <button
                  type="button"
                  onClick={() => setFilter("")}
                  aria-label="Clear search"
                  title="Clear search"
                  className="flex h-4 w-4 shrink-0 items-center justify-center rounded text-subtle hover:text-fg"
                >
                  <X className="h-3 w-3" />
                </button>
              )}
            </label>
          )}
          <span className="text-xs tabular-nums text-subtle">
            {filtered.length === total ? `${total.toLocaleString()} rows` : `${filtered.length.toLocaleString()} / ${total.toLocaleString()}`}
          </span>
          <button
            type="button"
            className="btn btn-outline h-7 px-2 text-xs"
            onClick={() => exportCsv(spec.title, spec.columns, filtered)}
            disabled={!filtered.length}
            title={filter ? "Export the matching rows as CSV" : "Export as CSV"}
          >
            <Download className="h-3.5 w-3.5" /> CSV
          </button>
        </div>
      </div>
      <DataTable columns={spec.columns} rows={filtered} totalRows={total} query={filter} />
    </div>
  );
}
