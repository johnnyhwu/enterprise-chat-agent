import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";
import { ChartCard } from "@/components/chat/ChartCard";
import { DataTable } from "@/components/chat/DataGrid";
import { ImageRefGrid, LazyAuthImage, stepGalleryIndex } from "@/components/chat/LazyAuthImage";
import { normalizeChart, visibleAxisUnit } from "@/lib/chart";
import { splitHighlight } from "@/lib/grid";
import { createBlobUrlCache } from "@/lib/imageCache";
import { extractClipboardFiles } from "@/lib/uploads";

// ============================================================================ 1. Multi-image gallery navigation & LazyAuthImage

describe("Lightbox gallery navigation & LazyAuthImage", () => {
  it("stepGalleryIndex wraps cleanly in both directions and clamps single-item galleries", () => {
    expect(stepGalleryIndex(0, 1, 3)).toBe(1);
    expect(stepGalleryIndex(2, 1, 3)).toBe(0);
    expect(stepGalleryIndex(0, -1, 3)).toBe(2);
    expect(stepGalleryIndex(1, -1, 3)).toBe(0);
    expect(stepGalleryIndex(0, 1, 1)).toBe(0);
    expect(stepGalleryIndex(0, -1, 1)).toBe(0);
  });

  it("ImageRefGrid renders all thumbnails in a multi-image turn", () => {
    const html = renderToStaticMarkup(
      createElement(ImageRefGrid, {
        refs: [
          { artifact_id: "a1", filename: "first.png", orig_width: 800, orig_height: 600 },
          { artifact_id: "a2", filename: "second.png", orig_width: 1200, orig_height: 900 },
        ],
      }),
    );
    expect(html).toContain('data-testid="image-ref-grid"');
    expect(html).toContain('aria-label="Open first.png"');
    expect(html).toContain('aria-label="Open second.png"');
  });

  it("LazyAuthImage renders cached blob URL immediately and stays interactive", async () => {
    const cache = createBlobUrlCache(async () => "blob:cached-1", () => {});
    await cache.get("a1");
    const html = renderToStaticMarkup(
      createElement(LazyAuthImage, { artifactId: "a1", filename: "shot.png", cache }),
    );
    expect(html).toContain('src="blob:cached-1"');
    expect(html).toContain("cursor-zoom-in");
    expect(html).not.toContain("disabled");
  });
});

// ============================================================================ 2. Bulletproof clipboard screenshot paste

describe("extractClipboardFiles", () => {
  const fixedNow = new Date(2026, 4, 9, 8, 5, 3); // 2026-05-09 08:05:03 local

  it("returns empty array for null or empty clipboardData", () => {
    expect(extractClipboardFiles(null, fixedNow)).toEqual([]);
    expect(extractClipboardFiles({ files: [], items: [] }, fixedNow)).toEqual([]);
  });

  it("renames generic image.<ext> and blank-named pasted images to unique screenshot filenames", () => {
    const f1 = new File([new Uint8Array([1, 2])], "image.png", { type: "image/png" });
    const f2 = new File([new Uint8Array([3, 4])], "", { type: "image/jpeg" });
    const f3 = new File([new Uint8Array([5, 6])], "IMAGE.WEBP", { type: "image/webp" });

    const out = extractClipboardFiles({ files: [f1, f2, f3] }, fixedNow);
    expect(out.map((f) => f.name)).toEqual([
      "screenshot-20260509-080503.png",
      "screenshot-20260509-080503-1.jpg",
      "screenshot-20260509-080503-2.webp",
    ]);
    expect(out[0].type).toBe("image/png");
    expect(out[1].type).toBe("image/jpeg");
    expect(out[2].type).toBe("image/webp");
  });

  it("falls back to clipboardData.items when files is empty and ignores non-file items", () => {
    const pasted = new File([new Uint8Array([9])], "image.png", { type: "image/png" });
    const out = extractClipboardFiles(
      {
        files: [],
        items: [
          { kind: "string", getAsFile: () => null },
          { kind: "file", getAsFile: () => pasted },
        ],
      },
      fixedNow,
    );
    expect(out).toHaveLength(1);
    expect(out[0].name).toBe("screenshot-20260509-080503.png");
  });

  it("preserves explicit non-generic filenames unchanged", () => {
    const namedImg = new File([new Uint8Array([1])], "architecture.png", { type: "image/png" });
    const csv = new File(["a,b\n1,2"], "sales.csv", { type: "text/csv" });
    const out = extractClipboardFiles({ files: [namedImg, csv] }, fixedNow);
    expect(out[0]).toBe(namedImg);
    expect(out[1]).toBe(csv);
  });
});

// ============================================================================ 3. Chart area type, visibleAxisUnit & expanded title

describe("Chart normalization, visibleAxisUnit & expanded ChartCard", () => {
  it("normalizeChart preserves 'area', 'line', and 'bar' series types", () => {
    const spec = normalizeChart({
      title: "Trend",
      data: [
        { q: "Q1", rev: "$100", margin: "20%", users: 50 },
        { q: "Q2", rev: "$150", margin: "25%", users: 80 },
      ],
      series: [
        { xKey: "q", yKey: "rev", type: "area", yName: "Revenue" },
        { xKey: "q", yKey: "margin", type: "line", yName: "Margin" },
        { xKey: "q", yKey: "users", type: "bar", yName: "Users" },
      ],
    })!;
    expect(spec).not.toBeNull();
    expect(spec.series.map((s) => s.type)).toEqual(["area", "line", "bar"]);
  });

  it("visibleAxisUnit recomputes Y-axis unit from currently visible series", () => {
    const spec = normalizeChart({
      title: "Revenue vs Growth",
      data: [
        { q: "Q1", rev: "$1,000", growth: "12%" },
        { q: "Q2", rev: "$1,400", growth: "18%" },
      ],
      series: [
        { xKey: "q", yKey: "rev", type: "bar", yName: "Revenue" },
        { xKey: "q", yKey: "growth", type: "line", yName: "Growth" },
      ],
    })!;
    // Mixed $ and % → no shared axis unit when both are visible.
    expect(spec.unit).toBeUndefined();
    expect(visibleAxisUnit(spec.series)).toBeUndefined();

    // Toggling off the % series restores $ on the Y-axis.
    expect(visibleAxisUnit([spec.series[0]])).toEqual({ prefix: "$", suffix: "" });
    // Toggling off the $ series restores % on the Y-axis.
    expect(visibleAxisUnit([spec.series[1]])).toEqual({ prefix: "", suffix: "%" });
    // Empty visible list → undefined.
    expect(visibleAxisUnit([])).toBeUndefined();
  });

  it("ChartCard omits duplicate title when expanded, keeps subtitle, and includes Export as SVG", () => {
    const spec = normalizeChart({
      title: "Quarterly Revenue",
      subtitle: "FY2026 actuals",
      data: [
        { q: "Q1", rev: "$100" },
        { q: "Q2", rev: "$150" },
      ],
      series: [{ xKey: "q", yKey: "rev", type: "area" }],
    })!;

    const compactHtml = renderToStaticMarkup(createElement(ChartCard, { spec }));
    expect(compactHtml).toContain("Quarterly Revenue");
    expect(compactHtml).toContain("FY2026 actuals");
    expect(compactHtml).toContain('aria-label="Export as SVG"');

    const expandedHtml = renderToStaticMarkup(createElement(ChartCard, { spec, expanded: true }));
    expect(expandedHtml).not.toContain(">Quarterly Revenue<");
    expect(expandedHtml).toContain("FY2026 actuals");
    expect(expandedHtml).toContain('aria-label="Export as SVG"');
  });
});

// ============================================================================ 4. DataGrid splitHighlight, sticky divider & pagination

describe("DataGrid splitHighlight & table polish", () => {
  it("splitHighlight splits case-insensitive matches and handles regex-special characters safely", () => {
    expect(splitHighlight("Hello World", "")).toEqual([{ text: "Hello World", match: false }]);
    expect(splitHighlight("", "abc")).toEqual([]);
    expect(splitHighlight("Foo bar FOO", "foo")).toEqual([
      { text: "Foo", match: true },
      { text: " bar ", match: false },
      { text: "FOO", match: true },
    ]);
    expect(splitHighlight("Cost: $1,200 (net)", "$1,200 (net)")).toEqual([
      { text: "Cost: ", match: false },
      { text: "$1,200 (net)", match: true },
    ]);
  });

  it("DataTable highlights matching query terms, adds sticky column divider, and shows First/Last buttons for >2 pages", () => {
    const rows = Array.from({ length: 12 }, (_, i) => ({ name: `Item ${i + 1}`, val: i * 10 }));
    const html = renderToStaticMarkup(
      createElement(DataTable, {
        columns: ["name", "val"],
        rows,
        query: "item",
        pageSize: 4,
      }),
    );
    expect(html).toContain("<mark");
    expect(html).toContain("border-r border-line/60");
    expect(html).toContain('aria-label="First page"');
    expect(html).toContain('aria-label="Last page"');
    expect(html).toContain("Page 1 / 3");
  });

  it("DataTable omits sticky divider for single-column tables and omits First/Last buttons for 2 pages", () => {
    const rows = Array.from({ length: 6 }, (_, i) => ({ name: `Row ${i + 1}` }));
    const html = renderToStaticMarkup(
      createElement(DataTable, {
        columns: ["name"],
        rows,
        pageSize: 4,
      }),
    );
    expect(html).not.toContain("border-r border-line/60");
    expect(html).not.toContain('aria-label="First page"');
    expect(html).not.toContain('aria-label="Last page"');
    expect(html).toContain("Page 1 / 2");
  });
});
