export const short = (id: string | null | undefined, n = 8): string => (id ?? "").slice(0, n);

export function relTime(iso: string | null | undefined, now = Date.now()): string {
  if (!iso) return "";
  const t = new Date(iso).getTime();
  if (Number.isNaN(t)) return "";
  const s = Math.max(0, (now - t) / 1000);
  if (s < 45) return "just now";
  if (s < 3600) return `${Math.floor(s / 60)}m`;
  if (s < 86400) return `${Math.floor(s / 3600)}h`;
  if (s < 7 * 86400) return `${Math.floor(s / 86400)}d`;
  return new Date(t).toLocaleDateString(undefined, { month: "short", day: "numeric" });
}

export function bytes(n: number): string {
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
  return `${(n / 1024 / 1024).toFixed(1)} MB`;
}

export function duration(ms: number): string {
  if (ms < 1000) return `${Math.max(1, Math.round(ms))}ms`;
  if (ms < 60_000) return `${(ms / 1000).toFixed(1)}s`;
  return `${Math.floor(ms / 60_000)}m ${Math.round((ms % 60_000) / 1000)}s`;
}

export function initials(name: string): string {
  const parts = name.trim().split(/\s+/).filter(Boolean);
  return ((parts[0]?.[0] ?? "?") + (parts.length > 1 ? (parts[parts.length - 1]?.[0] ?? "") : "")).toUpperCase();
}

export function titleFromPrompt(text: string): string {
  const one = text.replace(/\s+/g, " ").trim();
  return one.length > 60 ? `${one.slice(0, 57).trimEnd()}…` : one || "New conversation";
}

export { ACCEPTED_UPLOADS } from "./uploads";

export function parseCsv(text: string, max = 2000): { columns: string[]; rows: Record<string, string>[] } {
  const delim = text.split("\n", 1)[0]?.includes("\t") ? "\t" : ",";
  const out: string[][] = [];
  let row: string[] = [];
  let cell = "";
  let q = false;
  for (let i = 0; i < text.length && out.length <= max; i++) {
    const c = text[i];
    if (q) {
      if (c === '"' && text[i + 1] === '"') {
        cell += '"';
        i++;
      } else if (c === '"') q = false;
      else cell += c;
    } else if (c === '"') q = true;
    else if (c === delim) {
      row.push(cell);
      cell = "";
    } else if (c === "\n" || c === "\r") {
      if (c === "\r" && text[i + 1] === "\n") i++;
      row.push(cell);
      cell = "";
      if (row.some((x) => x !== "")) out.push(row);
      row = [];
    } else cell += c;
  }
  if (cell !== "" || row.length) {
    row.push(cell);
    out.push(row);
  }
  const columns = (out.shift() ?? []).map((c, i) => c.trim() || `col_${i + 1}`);
  return { columns, rows: out.map((r) => Object.fromEntries(columns.map((c, i) => [c, r[i] ?? ""]))) };
}

/**
 * Neutralise spreadsheet formula injection (CWE-1236): a cell that starts with `=`, `+`,
 * `-`, `@`, TAB or CR is prefixed with `'` so Excel / Sheets treat it as text. Plain
 * numbers (including negatives like `-12.5`) are left untouched.
 */
export function csvSafeCell(s: string): string {
  if (!/^[=+\-@\t\r]/.test(s)) return s;
  if (/^[-+]?(\d+\.?\d*|\.\d+)(e[-+]?\d+)?$/i.test(s)) return s;
  return `'${s}`;
}

function csvEscape(v: unknown): string {
  if (typeof v === "number") return Number.isFinite(v) ? String(v) : "";
  const raw = v === null || v === undefined ? "" : typeof v === "object" ? JSON.stringify(v) : String(v);
  const s = csvSafeCell(raw);
  return /[",\n\r\t]/.test(s) ? `"${s.replace(/"/g, '""')}"` : s;
}

/**
 * Positional CSV writer: row cells line up with `header` by index, so two columns that
 * share a header label (pivots, translated headers like 營收 / 營收) keep their own values.
 */
export function toCsvMatrix(header: readonly unknown[], rows: readonly (readonly unknown[])[]): string {
  return [header.map(csvEscape).join(","), ...rows.map((r) => header.map((_, i) => csvEscape(r[i])).join(","))].join("\n");
}

export function toCsv(columns: string[], rows: Record<string, unknown>[]): string {
  return toCsvMatrix(columns, rows.map((r) => columns.map((c) => r[c])));
}
