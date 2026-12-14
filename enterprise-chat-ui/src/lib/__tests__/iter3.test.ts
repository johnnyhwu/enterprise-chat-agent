import { afterEach, describe, expect, it, vi } from "vitest";
import { chartFromJsonPreview, clampDrawerWidth, fileKindLabel, isImageFile, isPreviewTruncated } from "@/lib/artifacts";
import {
  clampTooltipLeft,
  commonUnit,
  describePoint,
  formatWithUnit,
  normalizeChart,
  parseUnitNumber,
  textWidth,
  truncateToWidth,
  xAxisLayout,
} from "@/lib/chart";
import { backoffDelay, connectionNotice, DISCONNECTED_AFTER } from "@/lib/connection";
import { csvSafeCell, toCsv } from "@/lib/format";
import {
  compareCells,
  csvFilename,
  emptyMessage,
  filterRows,
  isNumericColumn,
  normalizeGrid,
  pageInfo,
  PAGE_SIZE,
  rangeLabel,
} from "@/lib/grid";
import { shortcutLabel } from "@/lib/keys";
import { splitRich } from "@/lib/markdown";
import { handleOverlayEscape, overlayCount, pushOverlay, resetOverlays } from "@/lib/overlayStack";
import { resolveRichBlock, type RichSegment } from "@/lib/richBlock";
import { availableQuickStarts, greeting, QUICK_STARTS } from "@/lib/welcome";

const richOf = (text: string): RichSegment => {
  const seg = splitRich(text).find((s) => s.kind !== "md");
  if (!seg) throw new Error("no rich segment");
  return seg;
};

const CHART_JSON = JSON.stringify({
  title: "Revenue",
  data: [
    { q: "Q1", rev: 10 },
    { q: "Q2", rev: 12 },
  ],
  series: [{ type: "bar", xKey: "q", yKey: "rev" }],
});

// ============================================================================ 1. chart / grid fences

describe("rich fences never spin forever (iter3 #1)", () => {
  it("unclosed fence while streaming → pending shimmer", () => {
    const seg = richOf("Here:\n```ag-chart\n{\"data\": [");
    expect(seg.complete).toBe(false);
    expect(resolveRichBlock(seg, true)).toEqual({ state: "pending" });
  });

  it("unclosed fence on a finished turn with truncated JSON → incomplete fallback card", () => {
    const seg = richOf('Here:\n```ag-chart\n{"title":"Rev","data":[{"q":"Q1","rev":1},{"q":"Q2","re');
    const r = resolveRichBlock(seg, false);
    expect(r.state).toBe("error");
    if (r.state !== "error") return;
    expect(r.title).toBe("Incomplete chart output");
    expect(r.incomplete).toBe(true);
    expect(r.reason).toMatch(/ended before/);
  });

  it("unclosed fence on a finished turn with complete JSON still renders the chart", () => {
    const seg = richOf("```ag-chart\n" + CHART_JSON);
    expect(seg.complete).toBe(false);
    const r = resolveRichBlock(seg, false);
    expect(r.state).toBe("chart");
    if (r.state === "chart") expect(r.incomplete).toBe(true);
  });

  it("closed fence with empty data → 'No data rows' (not a raw JSON dump)", () => {
    const r = resolveRichBlock(richOf('```ag-chart\n{"title":"x","data":[]}\n```'), false);
    expect(r).toMatchObject({ state: "error", title: "Couldn't display this chart", reason: "No data rows." });
  });

  it("closed fence with invalid JSON → invalid data reason", () => {
    const r = resolveRichBlock(richOf("```ag-grid\n{not json at all\n```"), false);
    expect(r).toMatchObject({ state: "error", kind: "grid", title: "Couldn't display this table" });
    if (r.state === "error") expect(r.reason).toMatch(/valid JSON/);
  });

  it("closed fence never stays pending even if a later segment is streaming", () => {
    const r = resolveRichBlock(richOf("```ag-chart\n" + CHART_JSON + "\n```\nmore"), true);
    expect(r.state).toBe("chart");
  });

  it("chart with series but no numeric values is not rendered as an empty plot", () => {
    expect(normalizeChart({ data: [{ q: "Q1", rev: "n/a" }], series: [{ xKey: "q", yKey: "rev" }] })).toBeNull();
  });

  it("grid with columns but no rows still renders (empty-state handled by the table)", () => {
    const r = resolveRichBlock(richOf('```ag-grid\n{"columnDefs":[{"field":"a"}],"rowData":[]}\n```'), false);
    expect(r.state).toBe("grid");
  });
});

// ============================================================================ 4. units & CJK axis labels

describe("unit-aware numbers (iter3 #4/#7)", () => {
  it.each([
    ["$1,234.50", 1234.5, "$", ""],
    ["12.5%", 12.5, "", "%"],
    ["1,234", 1234, "", ""],
    ["-$5", -5, "$", ""],
    ["$-5", -5, "$", ""],
    ["NT$1,000", 1000, "NT$", ""],
    ["¥300", 300, "¥", ""],
    ["42", 42, "", ""],
    ["1e3", 1000, "", ""],
  ])("parses %s", (input, value, prefix, suffix) => {
    expect(parseUnitNumber(input)).toEqual({ value, prefix, suffix });
  });

  it.each(["Q3", "FY2024", "abc", "", "  ", "1,23", "$", "12 apples"])("rejects %j", (input) => {
    expect(parseUnitNumber(input)).toBeNull();
  });

  it("keeps a common unit and drops mixed units", () => {
    expect(commonUnit(["$1", "$2", 3])).toEqual({ prefix: "$", suffix: "" });
    expect(commonUnit(["$1", "2%"])).toBeUndefined();
    expect(commonUnit([1, 2])).toBeUndefined();
  });

  it("formats with unit (sign before prefix, compact optional)", () => {
    expect(formatWithUnit(-1234.5, { prefix: "$" })).toBe("-$1,234.5");
    expect(formatWithUnit(45, { suffix: "%" })).toBe("45%");
    expect(formatWithUnit(1_200_000, { prefix: "$" }, true)).toBe("$1.2M");
  });

  it("normalizeChart preserves $ and % units per series and for the axis", () => {
    const spec = normalizeChart({
      data: [
        { m: "Jan", rev: "$1,000", margin: "12%" },
        { m: "Feb", rev: "$1,500", margin: "15%" },
      ],
      series: [
        { xKey: "m", yKey: "rev" },
        { xKey: "m", yKey: "margin", type: "line" },
      ],
      axes: [
        { position: "bottom", title: { text: "Month" } },
        { position: "left", title: { text: "USD" } },
      ],
    })!;
    expect(spec.series[0].values).toEqual([1000, 1500]);
    expect(spec.series[0].unit).toEqual({ prefix: "$", suffix: "" });
    expect(spec.series[1].unit).toEqual({ prefix: "", suffix: "%" });
    expect(spec.unit).toBeUndefined(); // mixed → no shared axis unit
    expect(spec.xLabel).toBe("Month");
    expect(spec.yLabel).toBe("USD");
    expect(describePoint(spec, 1)).toBe("Feb: rev $1,500, margin 15%");
  });

  it("does not treat Q1/Q2 labels as numeric (category key detection)", () => {
    const spec = normalizeChart({ data: [{ q: "Q1", v: "$1" }, { q: "Q2", v: "$2" }] })!;
    expect(spec.categories).toEqual(["Q1", "Q2"]);
    expect(spec.unit).toEqual({ prefix: "$", suffix: "" });
  });
});

describe("CJK-aware x-axis labels (iter3 #4)", () => {
  const cjk = "2024年第一季度營業收入";

  it("CJK glyphs are measured ~1em wide, much wider than Latin of the same length", () => {
    const latin = "a".repeat([...cjk].length);
    expect(textWidth(cjk, 11)).toBeGreaterThan(textWidth(latin, 11) * 1.4);
    expect(textWidth("營", 11)).toBe(11);
    expect(textWidth("Ａ", 11)).toBe(11); // full-width Latin
    expect(textWidth("한", 11)).toBe(11); // Hangul
  });

  it("truncates by width, not character count", () => {
    const t = truncateToWidth(cjk, 60, 11);
    expect(t.endsWith("…")).toBe(true);
    expect(textWidth(t, 11)).toBeLessThanOrEqual(60);
    expect(truncateToWidth("Q1", 60, 11)).toBe("Q1");
  });

  it("rotates/skips long CJK labels so they never overlap", () => {
    const cats = Array.from({ length: 8 }, (_, i) => `${cjk}${i}`);
    const layout = xAxisLayout(cats, 480, 11);
    const band = 480 / cats.length;
    expect(layout.rotate).toBe(true);
    // rotated labels need ≥ ~1.7em of horizontal room each
    expect(band * layout.every).toBeGreaterThanOrEqual(11 * 1.7);
    expect(layout.bottom).toBeGreaterThan(28);
  });

  it("short labels stay flat with every label shown", () => {
    const layout = xAxisLayout(["Q1", "Q2", "Q3", "Q4"], 480, 11);
    expect(layout).toMatchObject({ every: 1, rotate: false, bottom: 28 });
  });

  it("flat labels never get a width larger than their spacing", () => {
    const cats = Array.from({ length: 30 }, (_, i) => `W${i + 1}`);
    const layout = xAxisLayout(cats, 300, 11);
    const band = 300 / 30;
    if (!layout.rotate) expect(layout.maxW).toBeLessThanOrEqual(band * layout.every);
    expect(layout.every).toBeGreaterThan(1);
  });
});

describe("chart tooltip clamping (iter3 #5)", () => {
  it("prefers the right side of the anchor", () => {
    expect(clampTooltipLeft(100, 150, 600, 10)).toBe(110);
  });
  it("flips left near the right edge", () => {
    expect(clampTooltipLeft(550, 150, 600, 10)).toBe(390);
  });
  it("stays inside the container when neither side fits", () => {
    expect(clampTooltipLeft(60, 150, 200, 10)).toBe(0);
    const left = clampTooltipLeft(180, 150, 200, 10);
    expect(left).toBeGreaterThanOrEqual(0);
    expect(left + 150).toBeLessThanOrEqual(200);
  });
  it("tooltip wider than container pins to 0", () => {
    expect(clampTooltipLeft(50, 400, 300)).toBe(0);
  });
});

// ============================================================================ 7. grid

describe("grid CSV export safety (iter3 #7)", () => {
  it.each([
    ["=HYPERLINK(\"http://x\")", "'=HYPERLINK(\"http://x\")"],
    ["+cmd|' /C calc'!A0", "'+cmd|' /C calc'!A0"],
    ["-2+3", "'-2+3"],
    ["@SUM(A1)", "'@SUM(A1)"],
    ["\tfoo", "'\tfoo"],
    ["\rfoo", "'\rfoo"],
  ])("neutralises %j", (input, out) => {
    expect(csvSafeCell(input)).toBe(out);
  });

  it("leaves plain values and negative numbers alone", () => {
    expect(csvSafeCell("hello")).toBe("hello");
    expect(csvSafeCell("-12.5")).toBe("-12.5");
    expect(csvSafeCell("a=b")).toBe("a=b");
  });

  it("toCsv applies the guard and still quotes correctly", () => {
    const csv = toCsv(["name", "v"], [
      { name: "=1+1", v: -3 },
      { name: 'say "hi", ok', v: null },
      { name: "\tx", v: 2 },
    ]);
    expect(csv.split("\n")).toEqual(["name,v", "'=1+1,-3", '"say ""hi"", ok",', "\"'\tx\",2"]);
  });

  it("CSV filename keeps CJK titles (no more _.csv)", () => {
    expect(csvFilename("各部門營收")).toBe("各部門營收.csv");
    expect(csvFilename("Q3 營收 / 成本: 比較?")).toBe("Q3_營收_成本_比較.csv");
    expect(csvFilename(undefined)).toBe("data.csv");
    expect(csvFilename("???")).toBe("data.csv");
    expect(csvFilename("x".repeat(200))).toBe(`${"x".repeat(80)}.csv`);
  });
});

describe("grid numeric sorting & alignment (iter3 #7)", () => {
  it("sorts currency / percent / thousands numerically, blanks last", () => {
    const vals = ["$1,234.50", "$99", "", "$10,000", null, "$5"];
    expect([...vals].sort(compareCells)).toEqual(["$5", "$99", "$1,234.50", "$10,000", "", null]);
    expect(["12.5%", "3%", "100%"].sort(compareCells)).toEqual(["3%", "12.5%", "100%"]);
  });

  it("text sorts naturally", () => {
    expect(["item 10", "item 2", "item 1"].sort(compareCells)).toEqual(["item 1", "item 2", "item 10"]);
  });

  it("detects formatted numeric columns for right-alignment", () => {
    const rows = [{ a: "$1,000", b: "12%", c: "North", d: "" }, { a: "$2", b: "1.5%", c: "South", d: null }];
    expect(isNumericColumn(rows, "a")).toBe(true);
    expect(isNumericColumn(rows, "b")).toBe(true);
    expect(isNumericColumn(rows, "c")).toBe(false);
    expect(isNumericColumn(rows, "d")).toBe(false); // all blank
  });
});

describe("grid pagination & empty states (iter3 #7)", () => {
  it("slices 5,000 rows into 50-row pages", () => {
    const p = pageInfo(5000, 0);
    expect(PAGE_SIZE).toBe(50);
    expect(p).toEqual({ page: 0, pages: 100, start: 0, end: 50, total: 5000 });
    expect(rangeLabel(p)).toBe("1–50 of 5,000");
    expect(rangeLabel(pageInfo(5000, 99))).toBe("4,951–5,000 of 5,000");
  });

  it("clamps out-of-range pages", () => {
    expect(pageInfo(120, 99).page).toBe(2);
    expect(pageInfo(120, -3).page).toBe(0);
    expect(pageInfo(0, 4)).toMatchObject({ page: 0, pages: 1, start: 0, end: 0 });
  });

  it("distinguishes an empty table from an empty filter result", () => {
    expect(emptyMessage(0, "")).toBe("No rows");
    expect(emptyMessage(0, "abc")).toBe("No rows");
    expect(emptyMessage(10, "abc")).toBe("No matching rows");
  });

  it("filters across columns case-insensitively", () => {
    const rows = [{ a: "North", b: 1 }, { a: "south", b: 2 }];
    expect(filterRows(rows, ["a", "b"], "SOUTH")).toEqual([rows[1]]);
    expect(filterRows(rows, ["a", "b"], "  ")).toBe(rows);
  });

  it("normalizeGrid tolerates junk column defs", () => {
    expect(normalizeGrid({ columnDefs: [null, 3, { field: "a" }], rowData: [{ a: 1 }] })?.columns).toEqual([{ field: "a", header: "a" }]);
  });
});

// ============================================================================ 6. overlay stack

describe("overlay Escape stack (iter3 #6)", () => {
  afterEach(() => resetOverlays());
  const esc = (extra: Record<string, unknown> = {}) => ({ key: "Escape", preventDefault: vi.fn(), ...extra });

  it("closes only the topmost overlay, LIFO", () => {
    const closed: string[] = [];
    const removers = ["sidebar", "drawer", "modal", "lightbox"].map((name) => {
      let remove: () => void = () => undefined;
      remove = pushOverlay(() => {
        closed.push(name);
        remove();
      });
      return remove;
    });
    expect(overlayCount()).toBe(4);
    for (let i = 0; i < 4; i++) expect(handleOverlayEscape(esc())).toBe(true);
    expect(closed).toEqual(["lightbox", "modal", "drawer", "sidebar"]);
    expect(overlayCount()).toBe(0);
    expect(handleOverlayEscape(esc())).toBe(false);
    removers.forEach((r) => r()); // idempotent
  });

  it("one Escape closes exactly one layer and prevents default", () => {
    const a = vi.fn();
    const b = vi.fn();
    pushOverlay(a);
    pushOverlay(b);
    const e = esc();
    handleOverlayEscape(e);
    expect(b).toHaveBeenCalledTimes(1);
    expect(a).not.toHaveBeenCalled();
    expect(e.preventDefault).toHaveBeenCalled();
  });

  it("removing a middle overlay keeps the order of the rest", () => {
    const calls: string[] = [];
    pushOverlay(() => calls.push("a"));
    const removeB = pushOverlay(() => calls.push("b"));
    pushOverlay(() => calls.push("c"));
    removeB();
    handleOverlayEscape(esc());
    handleOverlayEscape(esc());
    expect(calls).toEqual(["c", "c"]); // c was never removed by its close fn
  });

  it("ignores Escape already handled by an input/menu, IME composition, and other keys", () => {
    const close = vi.fn();
    pushOverlay(close);
    expect(handleOverlayEscape(esc({ defaultPrevented: true }))).toBe(false);
    expect(handleOverlayEscape(esc({ isComposing: true }))).toBe(false);
    expect(handleOverlayEscape(esc({ keyCode: 229 }))).toBe(false);
    expect(handleOverlayEscape({ key: "Enter" })).toBe(false);
    expect(close).not.toHaveBeenCalled();
  });

  it("isTop tracks the topmost overlay", () => {
    const a = pushOverlay(() => undefined);
    const b = pushOverlay(() => undefined);
    expect(a.isTop()).toBe(false);
    expect(b.isTop()).toBe(true);
    b();
    expect(a.isTop()).toBe(true);
  });
});

// ============================================================================ 8. connection

describe("SSE reconnect policy (iter3 #8)", () => {
  it("backs off 1s → 2s → 5s → 15s cap", () => {
    expect([1, 2, 3, 4, 5, 20].map(backoffDelay)).toEqual([1000, 2000, 5000, 15000, 15000, 15000]);
    expect(backoffDelay(0)).toBe(1000);
  });

  it("no notice while live, without a session, or on a normal idle connect", () => {
    expect(connectionNotice({ conn: "live", attempts: 0, busy: true, hasSession: true })).toBeNull();
    expect(connectionNotice({ conn: "reconnecting", attempts: 5, busy: true, hasSession: false })).toBeNull();
    expect(connectionNotice({ conn: "connecting", attempts: 0, busy: false, hasSession: true })).toBeNull();
  });

  it("mid-stream drop → resuming notice", () => {
    expect(connectionNotice({ conn: "reconnecting", attempts: 1, busy: true, hasSession: true })).toEqual({
      tone: "warn",
      text: "Connection interrupted — resuming…",
      action: false,
    });
  });

  it("repeated failures → Disconnected with manual Reconnect, even when idle", () => {
    const n = connectionNotice({ conn: "offline", attempts: DISCONNECTED_AFTER, busy: false, hasSession: true });
    expect(n).toMatchObject({ tone: "error", action: true });
  });
});

// ============================================================================ 2. artifacts, 6. shortcuts, 9. welcome

describe("artifacts drawer helpers (iter3 #2/#10)", () => {
  it("recognises image artifacts", () => {
    expect(isImageFile("chart.PNG")).toBe(true);
    expect(isImageFile("photo.jpeg")).toBe(true);
    expect(isImageFile("data.csv")).toBe(false);
  });

  it("one chart predicate for preview and canvas (requires series)", () => {
    expect(chartFromJsonPreview("a.json", CHART_JSON)?.title).toBe("Revenue");
    expect(chartFromJsonPreview("a.json", JSON.stringify({ data: [{ q: "a", v: 1 }] }))).toBeNull();
    expect(chartFromJsonPreview("a.txt", CHART_JSON)).toBeNull();
  });

  it("detects server-truncated previews (UTF-8 byte length)", () => {
    expect(isPreviewTruncated("abc", 3)).toBe(false);
    expect(isPreviewTruncated("abc", 1000)).toBe(true);
    expect(isPreviewTruncated("營", 3)).toBe(false);
    expect(isPreviewTruncated(undefined, 1000)).toBe(false);
  });

  it("quiet file kind label and clamped width", () => {
    expect(fileKindLabel("report.csv", "text/csv")).toBe("CSV");
    expect(fileKindLabel("blob", "application/json; charset=utf-8")).toBe("JSON");
    expect(clampDrawerWidth(100)).toBe(360);
    expect(clampDrawerWidth(9999)).toBe(720);
    expect(clampDrawerWidth(Number.NaN)).toBe(460);
  });
});

describe("shortcut hints (iter3 #6)", () => {
  it("Apple vs other platforms", () => {
    expect(shortcutLabel("k", { apple: true })).toBe("⌘K");
    expect(shortcutLabel("o", { apple: true, shift: true })).toBe("⌘⇧O");
    expect(shortcutLabel("k", { apple: false })).toBe("Ctrl K");
    expect(shortcutLabel("o", { apple: false, shift: true })).toBe("Ctrl Shift O");
  });
});

describe("welcome screen (iter3 #9)", () => {
  it("has no demo/debug copy", () => {
    for (const q of QUICK_STARTS) {
      expect(q.prompt).not.toMatch(/make a revenue chart|show finance revenue|docling|demo|test/i);
      expect(q.prompt.length).toBeGreaterThan(20);
    }
  });

  it("hides data prompts when no domain agent is granted", () => {
    expect(availableQuickStarts(0).every((q) => !q.needsDomainAgent)).toBe(true);
    expect(availableQuickStarts(2)).toHaveLength(QUICK_STARTS.length);
  });

  it("calm greeting (no 'Working late')", () => {
    expect(greeting(2)).toBe("Good evening");
    expect(greeting(9)).toBe("Good morning");
    expect(greeting(14)).toBe("Good afternoon");
    expect(greeting(20)).toBe("Good evening");
  });
});
