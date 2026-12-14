// Lane metadata helpers for the v0.3.0 four-lane upload pipeline (text / tabular / image / document).

import type { UploadLane, UploadLaneMeta } from "@/api/types";

export const IMAGE_EXTS = [".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".heic"] as const;
export const TABULAR_EXTS = [".csv", ".tsv", ".xlsx", ".sqlite"] as const;
export const DOCUMENT_EXTS = [".pdf", ".docx", ".pptx"] as const;
export const TEXT_EXTS = [".txt", ".md", ".json", ".log", ".py", ".js", ".ts", ".sql", ".yaml", ".yml", ".xml", ".html"] as const;

/** `accept` attribute for the file pickers. */
export const ACCEPTED_UPLOADS = [...IMAGE_EXTS, ...TABULAR_EXTS, ...DOCUMENT_EXTS, ...TEXT_EXTS].join(",");

export const UPLOAD_HINT = "Images (PNG, JPG, WebP, GIF, BMP, HEIC) · Tables (CSV, TSV, XLSX, SQLite) · Documents (PDF, DOCX, PPTX) · Text & code";

const LANES: ReadonlySet<string> = new Set<UploadLane>(["text", "tabular", "image", "document"]);

function ext(name: string): string {
  const i = name.lastIndexOf(".");
  return i < 0 ? "" : name.slice(i).toLowerCase();
}

/** Best-effort lane guess from a filename (used before the server answers / for old servers). */
export function laneForFilename(name: string): UploadLane {
  const e = ext(name);
  if ((IMAGE_EXTS as readonly string[]).includes(e)) return "image";
  if ((TABULAR_EXTS as readonly string[]).includes(e)) return "tabular";
  if ((DOCUMENT_EXTS as readonly string[]).includes(e)) return "document";
  return "text";
}

export interface LaneInput extends UploadLaneMeta {
  filename: string;
  content_type?: string;
}

/** Server lane when valid, else inferred from content type, then filename. */
export function uploadLane(u: LaneInput): UploadLane {
  if (u.lane && LANES.has(u.lane)) return u.lane;
  if (u.content_type?.startsWith("image/")) return "image";
  return laneForFilename(u.filename);
}

const posInt = (n: unknown): n is number => typeof n === "number" && Number.isFinite(n) && n > 0;

/** `1568×882` (original dimensions), or null when unknown. */
export function formatDimensions(w: unknown, h: unknown): string | null {
  return posInt(w) && posInt(h) ? `${Math.round(w)}×${Math.round(h)}` : null;
}

export interface UploadBadge {
  lane: UploadLane;
  /** Primary badge text (`Image`, `Tabular`, `PDF · 12 pages`, `Text`). */
  label: string;
  /** Secondary text (dimensions, summary, filename), if any. */
  detail: string | null;
  /** Amber warning badge, e.g. `3 scanned`. */
  warning: string | null;
}

const DOC_KIND: Record<string, string> = { ".pdf": "PDF", ".docx": "DOCX", ".pptx": "PPTX" };

export function formatUploadBadge(u: LaneInput): UploadBadge {
  const lane = uploadLane(u);
  const summary = u.summary?.trim() || null;
  switch (lane) {
    case "image":
      return { lane, label: "Image", detail: formatDimensions(u.orig_width, u.orig_height), warning: null };
    case "tabular":
      return { lane, label: "Tabular", detail: summary ?? u.filename, warning: null };
    case "document": {
      const kind = DOC_KIND[ext(u.filename)] ?? "Document";
      const pages = posInt(u.pages) ? ` · ${u.pages} page${u.pages === 1 ? "" : "s"}` : "";
      const scanned = Array.isArray(u.scanned_pages) ? u.scanned_pages.length : 0;
      return { lane, label: `${kind}${pages}`, detail: summary, warning: scanned > 0 ? `${scanned} scanned` : null };
    }
    default:
      return { lane, label: "Text", detail: summary, warning: null };
  }
}

// ------------------------------------------------------------------ clipboard paste

export interface ClipboardDataLike {
  files?: ArrayLike<File> | null;
  items?: ArrayLike<{ kind: string; getAsFile(): File | null }> | null;
}

const IMAGE_MIME_EXT: Record<string, string> = {
  "image/png": "png",
  "image/jpeg": "jpg",
  "image/jpg": "jpg",
  "image/webp": "webp",
  "image/gif": "gif",
  "image/bmp": "bmp",
  "image/heic": "heic",
  "image/heif": "heic",
};

const GENERIC_IMAGE_NAME = /^image(\.[a-z0-9]+)?$/i;
const pad2 = (n: number) => String(n).padStart(2, "0");

/**
 * Extract pasted files from `ClipboardEvent.clipboardData` (`files`, with fallback to
 * `items` where `kind === "file"`). Blank or generic `image.<ext>` pasted screenshots are
 * renamed to unique `screenshot-YYYYMMDD-HHMMSS[-N].<ext>` `File` objects.
 */
export function extractClipboardFiles(data: ClipboardDataLike | null | undefined, now: Date = new Date()): File[] {
  if (!data) return [];
  const raw: File[] = [];
  if (data.files && data.files.length > 0) {
    for (let i = 0; i < data.files.length; i++) {
      const f = data.files[i];
      if (f) raw.push(f);
    }
  } else if (data.items && data.items.length > 0) {
    for (let i = 0; i < data.items.length; i++) {
      const item = data.items[i];
      if (item && item.kind === "file") {
        const f = item.getAsFile();
        if (f) raw.push(f);
      }
    }
  }
  if (!raw.length) return [];

  const stamp = `${now.getFullYear()}${pad2(now.getMonth() + 1)}${pad2(now.getDate())}-${pad2(now.getHours())}${pad2(now.getMinutes())}${pad2(now.getSeconds())}`;
  let seq = 0;

  return raw.map((file) => {
    const trimmed = (file.name ?? "").trim();
    const isImage = file.type.startsWith("image/") || laneForFilename(trimmed) === "image";
    const needsRename = isImage && (!trimmed || GENERIC_IMAGE_NAME.test(trimmed));
    if (!needsRename) return file;

    const nameExt = ext(trimmed).slice(1);
    const fileExt = nameExt || IMAGE_MIME_EXT[file.type.toLowerCase()] || "png";
    const suffix = seq === 0 ? "" : `-${seq}`;
    seq++;
    const filename = `screenshot-${stamp}${suffix}.${fileExt}`;
    const type = file.type || `image/${fileExt === "jpg" ? "jpeg" : fileExt}`;
    return new File([file], filename, { type, lastModified: file.lastModified });
  });
}
