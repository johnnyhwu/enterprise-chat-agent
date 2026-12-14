import { describe, expect, it } from "vitest";
import {
  ACCEPTED_UPLOADS,
  formatDimensions,
  formatUploadBadge,
  laneForFilename,
  uploadLane,
} from "@/lib/uploads";

describe("formatUploadBadge — four lanes", () => {
  it("image: label + original dimensions", () => {
    expect(
      formatUploadBadge({ filename: "chart.png", lane: "image", orig_width: 1568, orig_height: 882, disp_width: 784, disp_height: 441 }),
    ).toEqual({ lane: "image", label: "Image", detail: "1568×882", warning: null });
  });

  it("image without dimensions has no detail", () => {
    expect(formatUploadBadge({ filename: "x.webp", lane: "image" }).detail).toBeNull();
  });

  it("tabular: summary preferred, filename fallback", () => {
    expect(formatUploadBadge({ filename: "sales.csv", lane: "tabular", summary: "1,204 rows × 8 cols" })).toEqual({
      lane: "tabular",
      label: "Tabular",
      detail: "1,204 rows × 8 cols",
      warning: null,
    });
    expect(formatUploadBadge({ filename: "sales.xlsx", lane: "tabular", summary: "  " }).detail).toBe("sales.xlsx");
  });

  it("document: `PDF · N pages`, no warning when nothing is scanned", () => {
    expect(formatUploadBadge({ filename: "Q3.pdf", lane: "document", pages: 12, scanned_pages: [] })).toEqual({
      lane: "document",
      label: "PDF · 12 pages",
      detail: null,
      warning: null,
    });
  });

  it("document: amber `K scanned` badge for scanned pages", () => {
    const b = formatUploadBadge({ filename: "contract.PDF", lane: "document", pages: 5, scanned_pages: [2, 3, 5] });
    expect(b.label).toBe("PDF · 5 pages");
    expect(b.warning).toBe("3 scanned");
  });

  it("document: singular page, DOCX kind, unknown page count", () => {
    expect(formatUploadBadge({ filename: "memo.pdf", lane: "document", pages: 1 }).label).toBe("PDF · 1 page");
    expect(formatUploadBadge({ filename: "deck.pptx", lane: "document", pages: 9 }).label).toBe("PPTX · 9 pages");
    expect(formatUploadBadge({ filename: "spec.docx", lane: "document" }).label).toBe("DOCX");
    expect(formatUploadBadge({ filename: "scan.pdf", lane: "document", pages: 0 }).label).toBe("PDF");
  });

  it("text: plain label with optional summary", () => {
    expect(formatUploadBadge({ filename: "main.py", lane: "text" })).toEqual({ lane: "text", label: "Text", detail: null, warning: null });
    expect(formatUploadBadge({ filename: "notes.md", lane: "text", summary: "320 lines" }).detail).toBe("320 lines");
  });
});

describe("lane inference (pre-v0.3.0 servers / before the upload returns)", () => {
  it.each([
    ["a.png", "image"],
    ["a.JPEG", "image"],
    ["a.heic", "image"],
    ["a.gif", "image"],
    ["a.bmp", "image"],
    ["a.csv", "tabular"],
    ["a.tsv", "tabular"],
    ["a.xlsx", "tabular"],
    ["a.sqlite", "tabular"],
    ["a.pdf", "document"],
    ["a.docx", "document"],
    ["a.pptx", "document"],
    ["a.py", "text"],
    ["README", "text"],
  ] as const)("%s → %s", (name, lane) => {
    expect(laneForFilename(name)).toBe(lane);
  });

  it("server lane wins; invalid lane falls back to content type then filename", () => {
    expect(uploadLane({ filename: "photo.png", lane: "document" })).toBe("document");
    expect(uploadLane({ filename: "blob", lane: "bogus" as never, content_type: "image/png" })).toBe("image");
    expect(uploadLane({ filename: "t.csv" })).toBe("tabular");
  });

  it("formatDimensions rejects missing / non-positive values", () => {
    expect(formatDimensions(1568, 882)).toBe("1568×882");
    expect(formatDimensions(undefined, 10)).toBeNull();
    expect(formatDimensions(0, 10)).toBeNull();
    expect(formatDimensions(Number.NaN, 10)).toBeNull();
  });

  it("file picker accepts all four lanes", () => {
    for (const e of [".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".heic", ".csv", ".tsv", ".xlsx", ".sqlite", ".pdf", ".docx", ".pptx", ".txt", ".py"]) {
      expect(ACCEPTED_UPLOADS.split(",")).toContain(e);
    }
  });
});
