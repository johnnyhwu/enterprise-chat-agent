import { memo, useEffect, useId, useMemo, useRef, useState, type FocusEvent, type MouseEvent } from "react";
import { createPortal } from "react-dom";
import clsx from "clsx";
import { AlertCircle, BarChart3, ExternalLink, Table2 } from "lucide-react";
import type { Token, TokensList } from "marked";
import type { Citation } from "@/api/types";
import { copyText } from "@/lib/hooks";
import { fencedCodeBlock, lexMarkdownBlocks, renderMarkdownToken, splitRich } from "@/lib/markdown";
import { resolveRichBlock, type RichSegment } from "@/lib/richBlock";
import { ChartCard } from "./ChartCard";
import { GridCard } from "./DataGrid";

const SOURCE_LABEL: Record<string, string> = {
  tkms: "Knowledge base",
  domain_agent: "Domain agent",
  user_upload: "Your file",
  web: "Web",
};

function shortLocator(locator: string): string {
  if (!locator) return "";
  if (/^https?:\/\//.test(locator)) {
    try {
      return new URL(locator).hostname.replace(/^www\./, "");
    } catch {
      return locator.replace(/^https?:\/\//, "");
    }
  }
  const parts = locator.split("/");
  return parts[parts.length - 1] || locator;
}

interface Props {
  text: string;
  streaming?: boolean;
  citations?: Citation[];
  onCite?: (n: number) => void;
  className?: string;
}

interface MdBlockProps {
  raw: string;
  token: Token;
  links: TokensList["links"];
  linksKey: string;
  caret: boolean;
}

/**
 * Memoized single top-level Markdown block. While streaming, only the final block's
 * `raw` changes, so earlier blocks keep their DOM nodes, text selection, code scroll
 * positions, Wrap/Expand toggles, and Copy button state intact.
 */
const MdBlock = memo(
  function MdBlock({ raw, token, links, linksKey, caret }: MdBlockProps) {
    const plainCode = caret && token.type === "code" && !raw.trimEnd().endsWith("```");
    const html = useMemo(() => renderMarkdownToken(token, links, { plainCode }), [raw, linksKey, plainCode]);
    return <div className={clsx("md-block", caret && "caret-last")} dangerouslySetInnerHTML={{ __html: html }} />;
  },
  // NOTE: `token` is intentionally not compared — `raw` identifies the token for a given
  // `lexMarkdownBlocks` output, and `linksKey` covers reference-link definitions. If lexing
  // ever starts changing a token without changing its `raw` (e.g. link-reference
  // resolution), include that input here or this memo will serve stale HTML.
  (prev, next) => prev.raw === next.raw && prev.caret === next.caret && prev.linksKey === next.linksKey,
);

const HtmlSegment = memo(function HtmlSegment({ text, caret }: { text: string; caret: boolean }) {
  const { blocks, links } = useMemo(() => lexMarkdownBlocks(text), [text]);
  const linksKey = useMemo(() => (Object.keys(links).length ? JSON.stringify(links) : ""), [links]);
  if (!blocks.length) {
    return caret ? <div className="prose-chat stream-caret" /> : null;
  }
  return (
    <div className="prose-chat">
      {blocks.map((b, idx) => (
        <MdBlock
          key={idx}
          raw={b.raw}
          token={b.token}
          links={links}
          linksKey={linksKey}
          caret={caret && idx === blocks.length - 1}
        />
      ))}
    </div>
  );
});

function Pending({ kind }: { kind: "chart" | "grid" }) {
  const Icon = kind === "chart" ? BarChart3 : Table2;
  return (
    <div className="card my-4 flex h-28 items-center justify-center gap-2 text-sm text-subtle">
      <Icon className="h-4 w-4" />
      <span className="shimmer-text">Rendering {kind === "chart" ? "chart" : "table"}…</span>
    </div>
  );
}

function RichFallback({ kind, title, reason, body }: { kind: "chart" | "grid"; title: string; reason: string; body: string }) {
  const Icon = kind === "chart" ? BarChart3 : Table2;
  return (
    <div className="card not-prose my-4 px-4 py-3" role="note" data-testid="rich-fallback">
      <div className="flex items-start gap-3">
        <span className="relative mt-0.5 shrink-0 text-subtle">
          <Icon className="h-4 w-4" />
          <AlertCircle className="absolute -bottom-1 -right-1 h-2.5 w-2.5 rounded-full bg-elev text-amber-500" />
        </span>
        <div className="min-w-0 flex-1">
          <div className="text-ui font-medium text-fg">{title}</div>
          <div className="mt-0.5 text-sm text-subtle">{reason}</div>
          {body.trim() && (
            <details className="group mt-2">
              <summary className="cursor-pointer select-none text-xs font-medium text-muted hover:text-fg">Show source</summary>
              <div className="mt-2">
                <HtmlSegment text={fencedCodeBlock("json", body)} caret={false} />
              </div>
            </details>
          )}
        </div>
      </div>
    </div>
  );
}

const RichBlock = memo(function RichBlock({ seg, streaming }: { seg: RichSegment; streaming: boolean }) {
  const res = useMemo(() => resolveRichBlock(seg, streaming), [seg.body, seg.complete, seg.kind, streaming]);
  switch (res.state) {
    case "pending":
      return <Pending kind={seg.kind} />;
    case "chart":
      return <ChartCard spec={res.spec} />;
    case "grid":
      return <GridCard spec={res.spec} />;
    default:
      return <RichFallback kind={res.kind} title={res.title} reason={res.reason} body={seg.body} />;
  }
});

interface CitePreviewState {
  citation: Citation;
  left: number;
  top: number;
  above: boolean;
}

function CitationPreviewCard({
  id,
  preview,
  onEnter,
  onLeave,
}: {
  id: string;
  preview: CitePreviewState;
  onEnter: () => void;
  onLeave: () => void;
}) {
  const { citation, left, top, above } = preview;
  const isUrl = /^https?:\/\//.test(citation.locator);
  const loc = shortLocator(citation.locator);
  if (typeof document === "undefined") return null;
  return createPortal(
    <div
      role="tooltip"
      id={id}
      onMouseEnter={onEnter}
      onMouseLeave={onLeave}
      style={{
        left,
        top,
        transform: above ? "translate(-50%, calc(-100% - 8px))" : "translate(-50%, 8px)",
      }}
      className="fixed z-[60] w-72 max-w-[calc(100vw-24px)] rounded-xl border border-line bg-elev p-3 shadow-modal animate-fadeIn"
    >
      <div className="flex items-start gap-2">
        <span className="mt-0.5 flex h-4 min-w-[16px] shrink-0 items-center justify-center rounded bg-fg/[0.08] px-1 text-2xs font-semibold text-muted">
          {citation.index}
        </span>
        <div className="min-w-0 flex-1">
          <div className="truncate text-sm font-medium text-fg">{citation.title}</div>
          <div className="mt-0.5 flex items-center gap-1.5 text-xs text-subtle">
            <span className="chip shrink-0 whitespace-nowrap py-0">{SOURCE_LABEL[citation.source_type] ?? citation.source_type}</span>
            {loc &&
              (isUrl ? (
                <a
                  href={citation.locator}
                  target="_blank"
                  rel="noopener noreferrer"
                  className="inline-flex min-w-0 items-center gap-0.5 truncate hover:text-accent hover:underline"
                >
                  <span className="truncate">{loc}</span>
                  <ExternalLink className="h-2.5 w-2.5 shrink-0" />
                </a>
              ) : (
                <span className="truncate">{loc}</span>
              ))}
          </div>
        </div>
      </div>
      {citation.excerpt && <p className="mt-2 line-clamp-3 text-xs leading-5 text-muted">{citation.excerpt}</p>}
    </div>,
    document.body,
  );
}

/** GFM markdown (sanitised) + interactive ag-chart / ag-grid blocks + citation badges & hover preview. */
export const Markdown = memo(function Markdown({ text, streaming = false, citations, onCite, className }: Props) {
  const segments = useMemo(() => splitRich(text), [text]);
  const citeMap = useMemo(() => {
    const m = new Map<number, Citation>();
    for (const c of citations ?? []) if (!m.has(c.index)) m.set(c.index, c);
    return m;
  }, [citations]);

  const [preview, setPreview] = useState<CitePreviewState | null>(null);
  const hideTimer = useRef<number | null>(null);

  const clearHide = () => {
    if (hideTimer.current !== null) {
      window.clearTimeout(hideTimer.current);
      hideTimer.current = null;
    }
  };
  const scheduleHide = () => {
    clearHide();
    hideTimer.current = window.setTimeout(() => {
      setPreview(null);
      hideTimer.current = null;
    }, 120);
  };

  useEffect(() => () => clearHide(), []);

  // The preview is `position: fixed` at coordinates captured on hover: close it when the
  // page scrolls under it (wheel without moving the mouse fires no mouseout) or on Escape.
  const tooltipId = useId();
  const anchorRef = useRef<HTMLElement | null>(null);
  const open = preview !== null;
  useEffect(() => {
    if (!open) {
      anchorRef.current?.removeAttribute("aria-describedby");
      anchorRef.current = null;
      return;
    }
    const close = () => {
      clearHide();
      setPreview(null);
    };
    const onKey = (e: KeyboardEvent) => {
      if (e.key !== "Escape" || e.defaultPrevented) return;
      // Dismiss just the preview; don't let the overlay stack close a layer beneath it.
      e.preventDefault();
      close();
    };
    window.addEventListener("scroll", close, { capture: true, passive: true });
    document.addEventListener("keydown", onKey);
    return () => {
      window.removeEventListener("scroll", close, { capture: true });
      document.removeEventListener("keydown", onKey);
    };
  }, [open]);

  const showCitePreview = (el: HTMLElement) => {
    const n = Number(el.dataset.cite);
    const citation = citeMap.get(n);
    if (!citation) return;
    clearHide();
    const r = el.getBoundingClientRect();
    const vw = window.innerWidth;
    const halfCard = 144;
    const rawLeft = r.left + r.width / 2;
    const left = Math.max(halfCard + 12, Math.min(vw - halfCard - 12, rawLeft));
    const above = r.top > 180;
    if (anchorRef.current && anchorRef.current !== el) anchorRef.current.removeAttribute("aria-describedby");
    anchorRef.current = el;
    el.setAttribute("aria-describedby", tooltipId);
    setPreview({ citation, left, top: above ? r.top : r.bottom, above });
  };

  const onMouseOver = (e: MouseEvent<HTMLDivElement>) => {
    const cite = (e.target as HTMLElement).closest<HTMLElement>("[data-cite]");
    if (cite) showCitePreview(cite);
  };
  const onMouseOut = (e: MouseEvent<HTMLDivElement>) => {
    const cite = (e.target as HTMLElement).closest<HTMLElement>("[data-cite]");
    if (cite) scheduleHide();
  };
  const onFocus = (e: FocusEvent<HTMLDivElement>) => {
    const cite = (e.target as HTMLElement).closest<HTMLElement>("[data-cite]");
    if (cite) showCitePreview(cite);
  };
  const onBlur = (e: FocusEvent<HTMLDivElement>) => {
    const cite = (e.target as HTMLElement).closest<HTMLElement>("[data-cite]");
    if (cite) scheduleHide();
  };

  const onClick = (e: MouseEvent<HTMLDivElement>) => {
    const target = e.target as HTMLElement;

    const copyBtn = target.closest<HTMLButtonElement>("[data-copy-code]");
    if (copyBtn) {
      const code = copyBtn.closest(".code-block")?.querySelector("code")?.textContent ?? "";
      const prevTimer = Number(copyBtn.dataset.timer ?? 0);
      if (prevTimer) window.clearTimeout(prevTimer);
      void copyText(code).then(
        () => {
          copyBtn.dataset.copied = "true";
          copyBtn.textContent = "Copied";
          const id = window.setTimeout(() => {
            delete copyBtn.dataset.copied;
            copyBtn.textContent = "Copy";
            delete copyBtn.dataset.timer;
          }, 1400);
          copyBtn.dataset.timer = String(id);
        },
        () => {
          copyBtn.textContent = "Failed";
          const id = window.setTimeout(() => {
            copyBtn.textContent = "Copy";
            delete copyBtn.dataset.timer;
          }, 1400);
          copyBtn.dataset.timer = String(id);
        },
      );
      return;
    }

    const wrapBtn = target.closest<HTMLButtonElement>("[data-wrap-code]");
    if (wrapBtn) {
      const block = wrapBtn.closest<HTMLElement>(".code-block");
      if (block) {
        const next = block.dataset.wrap !== "true";
        block.dataset.wrap = next ? "true" : "false";
        wrapBtn.setAttribute("aria-pressed", String(next));
      }
      return;
    }

    const expandBtn = target.closest<HTMLButtonElement>("[data-expand-code]");
    if (expandBtn) {
      const block = expandBtn.closest<HTMLElement>(".code-block");
      if (block) {
        const next = block.dataset.expanded !== "true";
        block.dataset.expanded = next ? "true" : "false";
        const lines = expandBtn.dataset.lines ?? "";
        expandBtn.textContent = next ? "Collapse" : `Show all ${lines} lines`;
      }
      return;
    }

    const cite = target.closest<HTMLElement>("[data-cite]");
    if (cite) {
      const n = Number(cite.dataset.cite);
      const found = citeMap.get(n);
      if (found && /^https?:\/\//.test(found.locator)) {
        window.open(found.locator, "_blank", "noopener,noreferrer");
      } else if (onCite) {
        onCite(n);
      }
    }
  };

  if (!text && streaming) return <div className={clsx("prose-chat stream-caret", className)} />;
  return (
    <div
      className={className}
      onClick={onClick}
      onMouseOver={onMouseOver}
      onMouseOut={onMouseOut}
      onFocus={onFocus}
      onBlur={onBlur}
    >
      {segments.map((seg, i) =>
        seg.kind === "md" ? (
          <HtmlSegment key={i} text={seg.text} caret={streaming && i === segments.length - 1} />
        ) : (
          <RichBlock key={i} seg={seg} streaming={streaming && i === segments.length - 1} />
        ),
      )}
      {preview && <CitationPreviewCard id={tooltipId} preview={preview} onEnter={clearHide} onLeave={scheduleHide} />}
    </div>
  );
});
