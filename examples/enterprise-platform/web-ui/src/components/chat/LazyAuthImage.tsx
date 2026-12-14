import { useEffect, useRef, useState, type RefObject } from "react";
import { createPortal } from "react-dom";
import clsx from "clsx";
import type { ImageRef } from "@/api/types";
import { ChevronLeft, ChevronRight, Download, ImageOff, Loader2, RefreshCw, X, ZoomIn, ZoomOut } from "lucide-react";
import { imageCache, type BlobUrlCache } from "@/lib/imageCache";
import { formatDimensions } from "@/lib/uploads";
import { useOverlay } from "@/lib/overlayStack";

// Browsers can't attach `Authorization: Bearer` to `<img src>`, so images are fetched with
// the token, turned into object URLs and cached app-wide (see lib/imageCache.ts).

type LoadState = { url: string | null; error: boolean };

/** Resolve `artifactId` through the cache once `enabled`; synchronous on a cache hit. */
function useBlobUrl(artifactId: string, enabled: boolean, cache: BlobUrlCache, retryKey = 0): LoadState {
  const [state, setState] = useState<LoadState>(() => ({ url: cache.peek(artifactId) ?? null, error: false }));
  useEffect(() => {
    const hit = cache.peek(artifactId);
    if (hit) {
      setState({ url: hit, error: false });
      return;
    }
    setState({ url: null, error: false });
    if (!enabled) return;
    let alive = true;
    cache.get(artifactId).then(
      (url) => alive && setState({ url, error: false }),
      () => alive && setState({ url: null, error: true }),
    );
    return () => {
      alive = false;
    };
  }, [artifactId, enabled, cache, retryKey]);
  return state;
}

/** True once the element has entered (or come within `rootMargin` of) the viewport. */
function useInView<T extends Element>(rootMargin = "200px"): [RefObject<T>, boolean] {
  const ref = useRef<T>(null);
  const [seen, setSeen] = useState(() => typeof IntersectionObserver === "undefined");
  useEffect(() => {
    if (seen) return;
    const el = ref.current;
    // Graceful fallback (JSDOM, very old browsers): load eagerly.
    if (!el || typeof IntersectionObserver === "undefined") {
      setSeen(true);
      return;
    }
    const io = new IntersectionObserver(
      (entries) => {
        if (entries.some((e) => e.isIntersecting)) {
          setSeen(true);
          io.disconnect();
        }
      },
      { rootMargin },
    );
    io.observe(el);
    return () => io.disconnect();
  }, [seen, rootMargin]);
  return [ref, seen];
}

export interface LightboxItem {
  artifactId: string;
  placeholderUrl?: string | null;
  alt: string;
  dims: string | null;
}

/** Step index through a gallery of `total` items, wrapping around. */
export function stepGalleryIndex(current: number, delta: -1 | 1, total: number): number {
  if (total <= 1) return Math.max(0, Math.min(current, total - 1));
  return (current + delta + total) % total;
}

export interface LazyAuthImageProps {
  /** Full-resolution artifact (lightbox + download). */
  artifactId: string;
  /** Downscaled display artifact used for the thumbnail, when the server produced one. */
  displayArtifactId?: string;
  filename?: string;
  origWidth?: number;
  origHeight?: number;
  /** Thumbnail box classes (size). Defaults to a 96px square. */
  className?: string;
  /** Disable the click-to-zoom lightbox. */
  noLightbox?: boolean;
  /** `cover` (thumbnail crop, default) or `contain` (whole image, e.g. file preview). */
  fit?: "cover" | "contain";
  cache?: BlobUrlCache;
  /** Optional external lightbox opener (used by `ImageRefGrid` for multi-image gallery). */
  onOpen?: () => void;
}

export function LazyAuthImage({
  artifactId,
  displayArtifactId,
  filename,
  origWidth,
  origHeight,
  className,
  noLightbox,
  fit = "cover",
  cache = imageCache,
  onOpen,
}: LazyAuthImageProps) {
  const thumbId = displayArtifactId ?? artifactId;
  const [boxRef, inView] = useInView<HTMLButtonElement>();
  const [retryKey, setRetryKey] = useState(0);
  const { url, error } = useBlobUrl(thumbId, inView, cache, retryKey);
  const [open, setOpen] = useState(false);
  const alt = filename ?? "Attached image";
  const dims = formatDimensions(origWidth, origHeight);

  return (
    <>
      <button
        ref={boxRef}
        type="button"
        disabled={noLightbox && !error}
        onClick={() => {
          if (error) {
            setRetryKey((k) => k + 1);
          } else if (!noLightbox) {
            if (onOpen) onOpen();
            else setOpen(true);
          }
        }}
        title={error ? `Retry loading ${alt}` : dims ? `${alt} · ${dims}` : alt}
        aria-label={error ? `Retry loading ${alt}` : noLightbox ? alt : `Open ${alt}`}
        data-testid="lazy-auth-image"
        className={clsx(
          "relative block shrink-0 overflow-hidden rounded-lg border border-line bg-hover",
          error && "cursor-pointer transition-colors hover:bg-hover/80",
          !noLightbox && !error && "cursor-zoom-in transition-opacity hover:opacity-90",
          className ?? "h-24 w-24",
        )}
      >
        {url ? (
          <img
            src={url}
            alt={alt}
            draggable={false}
            className={clsx("h-full w-full rounded-lg", fit === "contain" ? "object-contain" : "object-cover")}
          />
        ) : error ? (
          <span className="flex h-full w-full flex-col items-center justify-center gap-1 p-1 text-center text-2xs text-subtle">
            <ImageOff className="h-4 w-4" />
            <span>Image unavailable</span>
            <span className="inline-flex items-center gap-1 font-medium text-muted">
              <RefreshCw className="h-3 w-3" /> Retry
            </span>
          </span>
        ) : (
          <span className="block h-full w-full animate-pulse bg-gradient-to-r from-hover via-line/60 to-hover" aria-label="Loading image" />
        )}
      </button>
      {open && !onOpen && (
        <ImageLightbox
          items={[{ artifactId, placeholderUrl: url, alt, dims }]}
          index={0}
          onIndexChange={() => {}}
          onClose={() => setOpen(false)}
          cache={cache}
        />
      )}
    </>
  );
}

function ImageLightbox({
  items,
  index,
  onIndexChange,
  onClose,
  cache,
}: {
  items: LightboxItem[];
  index: number;
  onIndexChange: (next: number) => void;
  onClose: () => void;
  cache: BlobUrlCache;
}) {
  const safeIndex = Math.max(0, Math.min(index, items.length - 1));
  const item = items[safeIndex];
  const multi = items.length > 1;
  const [zoomed, setZoomed] = useState(false);
  const [retryKey, setRetryKey] = useState(0);
  const { url, error } = useBlobUrl(item.artifactId, true, cache, retryKey);
  const dialogRef = useRef<HTMLDivElement>(null);
  const closeRef = useRef<HTMLButtonElement>(null);
  // Topmost layer of the shared overlay stack: Escape closes only the lightbox, focus is
  // trapped inside it and returns to the thumbnail afterwards.
  useOverlay(true, onClose, { trapRef: dialogRef, initialFocusRef: closeRef });

  // Reset zoom and retry counter whenever the active gallery image changes.
  useEffect(() => {
    setZoomed(false);
    setRetryKey(0);
  }, [safeIndex]);

  useEffect(() => {
    if (!multi) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "ArrowLeft") {
        e.preventDefault();
        onIndexChange(stepGalleryIndex(safeIndex, -1, items.length));
      } else if (e.key === "ArrowRight") {
        e.preventDefault();
        onIndexChange(stepGalleryIndex(safeIndex, 1, items.length));
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [multi, safeIndex, items.length, onIndexChange]);

  const shown = url ?? item.placeholderUrl ?? null;
  return createPortal(
    <div
      ref={dialogRef}
      role="dialog"
      aria-modal="true"
      aria-label={item.alt}
      className="fixed inset-0 z-[95] flex flex-col items-center justify-center bg-black/80 p-4 backdrop-blur-sm animate-fadeIn"
      onClick={onClose}
    >
      {multi && (
        <>
          <button
            type="button"
            onClick={(e) => {
              e.stopPropagation();
              onIndexChange(stepGalleryIndex(safeIndex, -1, items.length));
            }}
            aria-label="Previous image"
            title="Previous image (←)"
            className="fixed left-4 top-1/2 z-10 flex h-10 w-10 -translate-y-1/2 items-center justify-center rounded-full bg-black/60 text-white hover:bg-black/80"
          >
            <ChevronLeft className="h-5 w-5" />
          </button>
          <button
            type="button"
            onClick={(e) => {
              e.stopPropagation();
              onIndexChange(stepGalleryIndex(safeIndex, 1, items.length));
            }}
            aria-label="Next image"
            title="Next image (→)"
            className="fixed right-4 top-1/2 z-10 flex h-10 w-10 -translate-y-1/2 items-center justify-center rounded-full bg-black/60 text-white hover:bg-black/80"
          >
            <ChevronRight className="h-5 w-5" />
          </button>
        </>
      )}
      <div className="relative flex max-h-full max-w-full flex-col items-center gap-3" onClick={(e) => e.stopPropagation()}>
        <div className={clsx("relative", zoomed && "max-h-[80vh] max-w-[92vw] overflow-auto rounded-lg")}>
          {shown ? (
            <img
              src={shown}
              alt={item.alt}
              onClick={() => setZoomed((z) => !z)}
              className={clsx(
                "rounded-lg shadow-modal",
                zoomed ? "max-w-none cursor-zoom-out" : "max-h-[80vh] max-w-[92vw] object-contain cursor-zoom-in",
                !url && "blur-[1px]",
              )}
            />
          ) : error ? (
            <button
              type="button"
              onClick={() => setRetryKey((k) => k + 1)}
              className="flex h-48 w-72 flex-col items-center justify-center gap-2 rounded-lg bg-elev text-sm text-subtle hover:bg-hover"
            >
              <ImageOff className="h-6 w-6" />
              <span>Image unavailable</span>
              <span className="inline-flex items-center gap-1 text-xs font-medium text-muted">
                <RefreshCw className="h-3.5 w-3.5" /> Retry
              </span>
            </button>
          ) : (
            <div className="h-48 w-72 animate-pulse rounded-lg bg-elev" />
          )}
          {!url && !error && shown && (
            <Loader2 className="absolute right-3 top-3 h-4 w-4 animate-spin text-white/80" aria-label="Loading full resolution" />
          )}
        </div>
        <div className="flex items-center gap-3 rounded-full bg-black/60 px-4 py-1.5 text-sm text-white/90">
          {multi && (
            <span className="tabular-nums text-white/75" data-testid="lightbox-counter">
              {safeIndex + 1} / {items.length}
            </span>
          )}
          <span className="max-w-[40vw] truncate" title={item.alt}>
            {item.alt}
          </span>
          {item.dims && <span className="tabular-nums text-white/60">{item.dims}</span>}
          {shown && (
            <button
              type="button"
              onClick={() => setZoomed((z) => !z)}
              aria-label={zoomed ? "Fit to screen" : "Zoom to actual size"}
              title={zoomed ? "Fit to screen" : "Zoom to 1:1 actual size"}
              className="inline-flex items-center gap-1 font-medium text-white/90 hover:text-white"
            >
              {zoomed ? <ZoomOut className="h-3.5 w-3.5" /> : <ZoomIn className="h-3.5 w-3.5" />}
              <span>{zoomed ? "Fit" : "1:1"}</span>
            </button>
          )}
          {url && (
            <a href={url} download={item.alt} className="inline-flex items-center gap-1 font-medium text-white hover:underline">
              <Download className="h-3.5 w-3.5" /> Download
            </a>
          )}
        </div>
        <button
          ref={closeRef}
          type="button"
          onClick={onClose}
          aria-label="Close image"
          className="absolute -right-2 -top-2 flex h-8 w-8 items-center justify-center rounded-full bg-black/70 text-white hover:bg-black"
        >
          <X className="h-4 w-4" />
        </button>
      </div>
    </div>,
    document.body,
  );
}

/** Responsive thumbnail grid for a user turn's `image_refs`. */
export function ImageRefGrid({ refs, className }: { refs: ImageRef[]; className?: string }) {
  const [activeIdx, setActiveIdx] = useState<number | null>(null);
  if (!refs.length) return null;
  const single = refs.length === 1;
  const items: LightboxItem[] = refs.map((r) => ({
    artifactId: r.artifact_id,
    placeholderUrl: imageCache.peek(r.display_artifact_id ?? r.artifact_id) ?? null,
    alt: r.filename ?? "Attached image",
    dims: formatDimensions(r.orig_width, r.orig_height),
  }));
  return (
    <div className={clsx("flex max-w-[85%] flex-wrap justify-end gap-2", className)} data-testid="image-ref-grid">
      {refs.map((r, idx) => (
        <LazyAuthImage
          key={r.artifact_id}
          artifactId={r.artifact_id}
          displayArtifactId={r.display_artifact_id}
          filename={r.filename}
          origWidth={r.orig_width}
          origHeight={r.orig_height}
          onOpen={() => setActiveIdx(idx)}
          className={single ? "h-48 w-64 max-w-full sm:h-56 sm:w-80" : "h-28 w-28 sm:h-32 sm:w-32"}
        />
      ))}
      {activeIdx !== null && (
        <ImageLightbox
          items={items}
          index={activeIdx}
          onIndexChange={setActiveIdx}
          onClose={() => setActiveIdx(null)}
          cache={imageCache}
        />
      )}
    </div>
  );
}
