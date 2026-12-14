import { useEffect, useMemo, useRef, useState, type PointerEvent as ReactPointerEvent } from "react";
import clsx from "clsx";
import {
  ArrowLeft,
  Download,
  File,
  FileCode2,
  FileJson,
  FileSpreadsheet,
  FileText,
  FolderOpen,
  Image as ImageIcon,
  Loader2,
  Maximize2,
  RefreshCw,
  X,
} from "lucide-react";
import { api } from "@/api/client";
import type { Artifact, ArtifactDetail } from "@/api/types";
import {
  chartFromJsonPreview,
  clampDrawerWidth,
  DRAWER_DEFAULT_W,
  fileExt as ext,
  fileKindLabel,
  isImageFile,
  isPreviewTruncated,
} from "@/lib/artifacts";
import { parseLooseJson } from "@/lib/chart";
import { bytes, parseCsv, relTime, short } from "@/lib/format";
import { useMediaQuery } from "@/lib/hooks";
import { fencedCodeBlock } from "@/lib/markdown";
import { useOverlay } from "@/lib/overlayStack";
import { setState, toast, useStore } from "@/store/store";
import { ChartCard } from "./chat/ChartCard";
import { DataTable } from "./chat/DataGrid";
import { LazyAuthImage } from "./chat/LazyAuthImage";
import { Markdown } from "./chat/Markdown";

/** At ≥xl the drawer docks beside the chat; below it is an overlay so the chat never collapses. */
const DOCK_QUERY = "(min-width: 1280px)";
const WIDTH_KEY = "enterprise-chat.artifactsWidth";

function FileIcon({ name, className }: { name: string; className?: string }) {
  const e = ext(name);
  const Icon =
    e === "json"
      ? FileJson
      : ["csv", "tsv", "xlsx"].includes(e)
        ? FileSpreadsheet
        : ["py", "js", "ts", "sql"].includes(e)
          ? FileCode2
          : isImageFile(name)
            ? ImageIcon
            : ["md", "txt", "log", "pdf", "docx"].includes(e)
              ? FileText
              : File;
  return <Icon className={className} />;
}

function Preview({ sid, detail }: { sid: string; detail: ArtifactDetail }) {
  const e = ext(detail.filename);
  const text = detail.preview;
  const image = isImageFile(detail.filename);
  const content = useMemo(() => {
    if (text === undefined || image) return null;
    if (e === "json") {
      const chart = chartFromJsonPreview(detail.filename, text);
      if (chart) return { kind: "chart" as const, chart };
      const parsed = parseLooseJson(text);
      return { kind: "code" as const, lang: "json", body: parsed ? JSON.stringify(parsed, null, 2) : text };
    }
    if (e === "csv" || e === "tsv") return { kind: "csv" as const, ...parseCsv(text) };
    if (e === "md") return { kind: "md" as const, body: text };
    if (e === "py") return { kind: "code" as const, lang: "python", body: text };
    return { kind: "text" as const, body: text };
  }, [text, e, image, detail.filename]);

  if (image) {
    return (
      <LazyAuthImage
        artifactId={detail.id}
        filename={detail.filename}
        fit="contain"
        className="h-[min(60vh,520px)] w-full bg-panel"
      />
    );
  }

  if (!content) {
    return (
      <div className="flex flex-col items-center gap-3 rounded-xl border border-dashed border-line px-6 py-10 text-center text-sm text-subtle">
        <FileIcon name={detail.filename} className="h-8 w-8" />
        {detail.size_bytes > 64 * 1024 ? "This file is too large to preview." : "No preview available for this file type."}
        <button type="button" className="btn btn-outline" onClick={() => void download(sid, detail)}>
          <Download className="h-3.5 w-3.5" /> Download
        </button>
      </div>
    );
  }
  switch (content.kind) {
    case "chart":
      return <ChartCard spec={content.chart} />;
    case "csv":
      return <DataTable columns={content.columns} rows={content.rows} maxHeight={520} />;
    case "md":
      return <Markdown text={content.body} className="rounded-xl border border-line p-4" />;
    case "code":
      return <Markdown text={fencedCodeBlock(content.lang, content.body)} />;
    default:
      return (
        <pre className="max-h-[60vh] overflow-auto whitespace-pre-wrap rounded-xl border border-line bg-panel p-3 font-mono text-xs leading-5 text-fg">
          {content.body}
        </pre>
      );
  }
}

async function download(sid: string, a: Artifact) {
  try {
    await api.downloadArtifact(sid, a.id, a.filename);
  } catch (e) {
    toast((e as Error).message, "error");
  }
}

function loadWidth(): number {
  try {
    const v = Number(localStorage.getItem(WIDTH_KEY));
    return v ? clampDrawerWidth(v) : DRAWER_DEFAULT_W;
  } catch {
    return DRAWER_DEFAULT_W;
  }
}

export function ArtifactsDrawer() {
  const open = useStore((s) => s.artifactsOpen);
  const sid = useStore((s) => s.activeSid);
  const version = useStore((s) => s.artifactsVersion);
  const docked = useMediaQuery(DOCK_QUERY);
  const [scope, setScope] = useState<"active" | "all">("active");
  const [items, setItems] = useState<Artifact[] | null>(null);
  const [loading, setLoading] = useState(false);
  const [selected, setSelected] = useState<ArtifactDetail | null>(null);
  const [loadingDetail, setLoadingDetail] = useState(false);
  const [width, setWidth] = useState(loadWidth);
  const reqId = useRef(0);
  const asideRef = useRef<HTMLElement>(null);
  const closeBtnRef = useRef<HTMLButtonElement>(null);

  const close = () => setState({ artifactsOpen: false });
  // Overlay mode (<xl): modal — Escape closes, focus trapped & restored.
  // Docked (≥xl): Escape closes only while focus is inside the drawer.
  useOverlay(open && !!sid, close, docked ? { scopeRef: asideRef } : { trapRef: asideRef, initialFocusRef: closeBtnRef });

  useEffect(() => {
    reqId.current++;
    setSelected(null);
    setItems(null);
  }, [sid]);

  useEffect(() => {
    if (!open || !sid) return;
    let alive = true;
    setLoading(true);
    api
      .artifacts(sid, scope)
      .then((r) => alive && setItems(r.artifacts))
      .catch((e: Error) => alive && toast(e.message, "error"))
      .finally(() => alive && setLoading(false));
    return () => {
      alive = false;
    };
  }, [open, sid, scope, version]);

  // Last click wins, not last response.
  const select = async (a: Artifact) => {
    if (!sid) return;
    const id = ++reqId.current;
    setLoadingDetail(true);
    try {
      const detail = await api.artifact(sid, a.id);
      if (id === reqId.current) setSelected(detail);
    } catch (e) {
      if (id === reqId.current) toast((e as Error).message, "error");
    } finally {
      if (id === reqId.current) setLoadingDetail(false);
    }
  };

  const grouped = useMemo(() => {
    const list = (items ?? []).slice().sort((a, b) => (b.created_at ?? "").localeCompare(a.created_at ?? ""));
    const uploads = list.filter((a) => a.virtual_path.startsWith("/uploads/"));
    const outputs = list.filter((a) => !a.virtual_path.startsWith("/uploads/"));
    return [
      { label: "Generated", items: outputs },
      { label: "Uploads", items: uploads },
    ].filter((g) => g.items.length);
  }, [items]);

  const startResize = (e: ReactPointerEvent<HTMLDivElement>) => {
    e.preventDefault();
    const startX = e.clientX;
    const startW = width;
    let latest = startW;
    const onMove = (ev: PointerEvent) => {
      latest = clampDrawerWidth(startW + (startX - ev.clientX));
      setWidth(latest);
    };
    const onUp = () => {
      window.removeEventListener("pointermove", onMove);
      window.removeEventListener("pointerup", onUp);
      document.body.style.cursor = "";
      try {
        localStorage.setItem(WIDTH_KEY, String(latest));
      } catch {
        /* ignore */
      }
    };
    document.body.style.cursor = "col-resize";
    window.addEventListener("pointermove", onMove);
    window.addEventListener("pointerup", onUp);
  };

  if (!open || !sid) return null;
  const chart = selected ? chartFromJsonPreview(selected.filename, selected.preview) : null;
  const truncated = selected ? isPreviewTruncated(selected.preview, selected.size_bytes) : false;

  return (
    <>
      {!docked && <div className="fixed inset-0 z-40 bg-black/20 animate-fadeIn" onClick={close} aria-hidden />}
      <aside
        ref={asideRef}
        role={docked ? "complementary" : "dialog"}
        aria-modal={docked ? undefined : true}
        aria-label="Workspace files"
        style={docked ? { width } : undefined}
        className={clsx(
          "relative flex flex-col border-l border-line bg-bg",
          docked
            ? "shrink-0"
            : "fixed inset-y-0 right-0 z-50 w-full max-w-[520px] shadow-modal animate-slideIn",
        )}
      >
        {docked && (
          <div
            role="separator"
            aria-orientation="vertical"
            aria-label="Resize files panel"
            aria-valuenow={width}
            tabIndex={0}
            onPointerDown={startResize}
            onKeyDown={(e) => {
              if (e.key !== "ArrowLeft" && e.key !== "ArrowRight") return;
              e.preventDefault();
              const next = clampDrawerWidth(width + (e.key === "ArrowLeft" ? 24 : -24));
              setWidth(next);
              try {
                localStorage.setItem(WIDTH_KEY, String(next));
              } catch {
                /* ignore */
              }
            }}
            className="absolute inset-y-0 -left-1 z-10 w-2 cursor-col-resize outline-none hover:bg-accent/20 focus-visible:bg-accent/30"
          />
        )}
        <div className="flex h-14 shrink-0 items-center gap-2 border-b border-line/60 px-3">
          {selected ? (
            <button type="button" className="icon-btn" onClick={() => setSelected(null)} aria-label="Back to files">
              <ArrowLeft className="h-4 w-4" />
            </button>
          ) : (
            <FolderOpen className="ml-1.5 h-4 w-4 text-subtle" />
          )}
          <h2 className="min-w-0 flex-1 truncate text-ui font-medium text-fg">{selected ? selected.filename : "Files"}</h2>
          {selected ? (
            <>
              {chart && (
                <button
                  type="button"
                  className="icon-btn"
                  title="Open in canvas"
                  aria-label="Open in canvas"
                  onClick={() => setState({ canvas: { kind: "chart", title: chart.title, spec: chart } })}
                >
                  <Maximize2 className="h-4 w-4" />
                </button>
              )}
              <button type="button" className="btn btn-outline h-7 px-2 text-xs" onClick={() => void download(sid, selected)}>
                <Download className="h-3.5 w-3.5" /> Download
              </button>
            </>
          ) : (
            <>
              <div className="flex rounded-lg border border-line p-0.5 text-xs" role="group" aria-label="Scope">
                {(["active", "all"] as const).map((s) => (
                  <button
                    key={s}
                    type="button"
                    aria-pressed={scope === s}
                    onClick={() => setScope(s)}
                    className={clsx("rounded-md px-2 py-0.5 font-medium", scope === s ? "bg-hover text-fg" : "text-subtle hover:text-fg")}
                  >
                    {s === "active" ? "This branch" : "All branches"}
                  </button>
                ))}
              </div>
              <button
                type="button"
                className="icon-btn"
                title="Refresh"
                aria-label="Refresh files"
                onClick={() => setState((st) => ({ artifactsVersion: st.artifactsVersion + 1 }))}
              >
                <RefreshCw className={clsx("h-3.5 w-3.5", loading && "animate-spin")} />
              </button>
            </>
          )}
          <button ref={closeBtnRef} type="button" className="icon-btn" onClick={close} aria-label="Close files panel">
            <X className="h-4 w-4" />
          </button>
        </div>

        <div className="min-h-0 flex-1 overflow-y-auto p-3">
          {selected ? (
            <div className="space-y-3">
              <div className="text-xs text-subtle">
                {fileKindLabel(selected.filename, selected.content_type)} · {bytes(selected.size_bytes)}
                {selected.created_at && <> · {relTime(selected.created_at)}</>}
              </div>
              <Preview sid={sid} detail={selected} />
              {truncated && !isImageFile(selected.filename) && (
                <div className="text-xs text-subtle">
                  Showing the first {bytes(new TextEncoder().encode(selected.preview ?? "").length)} ·{" "}
                  <button type="button" className="font-medium text-accent hover:underline" onClick={() => void download(sid, selected)}>
                    Download
                  </button>{" "}
                  for the full file
                </div>
              )}
              <details className="rounded-lg border border-line/70 px-3 py-2 text-xs text-subtle">
                <summary className="cursor-pointer select-none font-medium text-muted hover:text-fg">Details</summary>
                <dl className="mt-2 grid grid-cols-[auto,1fr] gap-x-3 gap-y-1">
                  <dt>Path</dt>
                  <dd className="break-all font-mono text-xs">{selected.virtual_path}</dd>
                  <dt>Type</dt>
                  <dd className="break-all">{selected.content_type}</dd>
                  <dt>Branch</dt>
                  <dd className="font-mono text-xs">{short(selected.branch_id, 8)}</dd>
                  <dt>SHA-256</dt>
                  <dd className="break-all font-mono text-xs">{selected.sha256}</dd>
                </dl>
              </details>
            </div>
          ) : loadingDetail || (loading && !items) ? (
            <div className="flex justify-center pt-12 text-subtle">
              <Loader2 className="h-5 w-5 animate-spin" aria-label="Loading" />
            </div>
          ) : !grouped.length ? (
            <div className="flex flex-col items-center px-6 pt-16 text-center">
              <FolderOpen className="h-8 w-8 text-subtle" />
              <div className="mt-3 text-ui font-medium text-fg">No files yet</div>
              <div className="mt-1 text-sm text-subtle">
                {scope === "all"
                  ? "Uploaded and generated files appear here."
                  : "Uploaded and generated files on this branch appear here."}
              </div>
            </div>
          ) : (
            grouped.map((g) => (
              <div key={g.label} className="mb-4">
                <h3 className="px-1 pb-1.5 text-2xs font-medium uppercase tracking-wide text-subtle">{g.label}</h3>
                <ul className="space-y-1">
                  {g.items.map((a) => (
                    <li key={a.id}>
                      <div className="group flex items-center gap-3 rounded-lg px-2 py-2 hover:bg-hover focus-within:bg-hover">
                        <button
                          type="button"
                          onClick={() => void select(a)}
                          className="flex min-w-0 flex-1 items-center gap-3 rounded text-left"
                          aria-label={`Preview ${a.filename}`}
                        >
                          <span className="flex h-9 w-9 shrink-0 items-center justify-center rounded-lg border border-line bg-panel text-muted">
                            <FileIcon name={a.filename} className="h-4 w-4" />
                          </span>
                          <span className="min-w-0 flex-1">
                            <span className="block truncate text-sm font-medium text-fg">{a.filename}</span>
                            <span className="flex items-center gap-1.5 truncate text-xs text-subtle">
                              {a.status !== "ready" && (
                                <span className={clsx("font-medium", a.status === "failed" ? "text-danger" : "text-warn")}>{a.status}</span>
                              )}
                              {bytes(a.size_bytes)} · {relTime(a.created_at)}
                            </span>
                          </span>
                        </button>
                        <button
                          type="button"
                          className="icon-btn h-7 w-7 opacity-0 focus-visible:opacity-100 group-hover:opacity-100 group-focus-within:opacity-100 [@media(hover:none)]:opacity-100"
                          title="Download"
                          aria-label={`Download ${a.filename}`}
                          onClick={() => void download(sid, a)}
                        >
                          <Download className="h-3.5 w-3.5" />
                        </button>
                      </div>
                    </li>
                  ))}
                </ul>
              </div>
            ))
          )}
        </div>
      </aside>
    </>
  );
}
