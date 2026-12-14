// Pure helpers for the Artifacts drawer.

import { normalizeChart, parseLooseJson, type ChartSpec } from "./chart";

export const fileExt = (name: string): string => (name.includes(".") ? name.split(".").pop()!.toLowerCase() : "");

export const isImageFile = (name: string): boolean => /^(png|jpe?g|webp|gif|bmp|avif)$/.test(fileExt(name));

/**
 * One predicate for "this JSON artifact is a chart" so the inline preview and the
 * "Open in canvas" button always agree (the spec must declare `series`).
 */
export function chartFromJsonPreview(filename: string, preview: string | undefined): ChartSpec | null {
  if (fileExt(filename) !== "json" || !preview) return null;
  const parsed = parseLooseJson(preview);
  if (!parsed || typeof parsed !== "object" || !("series" in (parsed as object))) return null;
  return normalizeChart(parsed);
}

/** The server sent only the head of the file. */
export function isPreviewTruncated(preview: string | undefined, sizeBytes: number): boolean {
  if (preview === undefined) return false;
  const len = typeof TextEncoder !== "undefined" ? new TextEncoder().encode(preview).length : preview.length;
  return len < sizeBytes;
}

/** Quiet one-line metadata, e.g. "CSV · 12.4 KB". */
export function fileKindLabel(filename: string, contentType: string): string {
  const e = fileExt(filename);
  if (e) return e.toUpperCase();
  const sub = contentType.split("/")[1]?.split(/[;+]/)[0];
  return sub ? sub.toUpperCase() : "File";
}

export const DRAWER_MIN_W = 360;
export const DRAWER_MAX_W = 720;
export const DRAWER_DEFAULT_W = 460;

export const clampDrawerWidth = (w: number): number =>
  Number.isFinite(w) ? Math.round(Math.min(DRAWER_MAX_W, Math.max(DRAWER_MIN_W, w))) : DRAWER_DEFAULT_W;
