import { useEffect, useRef, useState } from "react";
import { X } from "lucide-react";
import { useOverlay } from "@/lib/overlayStack";
import { setState, useStore } from "@/store/store";
import { ChartCard } from "./chat/ChartCard";

const chartHeight = () => (typeof window === "undefined" ? 520 : Math.max(220, Math.min(520, window.innerHeight - 260)));

/** Full-screen canvas for inspecting a chart (or long text) artifact. */
export function CanvasModal() {
  const item = useStore((s) => s.canvas);
  const dialogRef = useRef<HTMLDivElement>(null);
  const closeRef = useRef<HTMLButtonElement>(null);
  const [height, setHeight] = useState(chartHeight);
  const close = () => setState({ canvas: null });
  useOverlay(!!item, close, { trapRef: dialogRef, initialFocusRef: closeRef });

  useEffect(() => {
    if (!item) return;
    const onResize = () => setHeight(chartHeight());
    onResize();
    window.addEventListener("resize", onResize);
    return () => window.removeEventListener("resize", onResize);
  }, [item]);

  if (!item) return null;
  return (
    <div className="fixed inset-0 z-[90] flex items-center justify-center bg-black/40 p-4 backdrop-blur-sm animate-fadeIn" onClick={close}>
      <div
        ref={dialogRef}
        role="dialog"
        aria-modal="true"
        aria-labelledby="canvas-title"
        className="flex max-h-full w-full max-w-5xl flex-col overflow-hidden rounded-2xl border border-line bg-elev shadow-modal"
        onClick={(e) => e.stopPropagation()}
      >
        <div className="flex h-12 shrink-0 items-center justify-between gap-3 border-b border-line px-4">
          <h2 id="canvas-title" className="min-w-0 truncate text-ui font-medium text-fg">
            {item.title || "Canvas"}
          </h2>
          <button ref={closeRef} type="button" className="icon-btn" onClick={close} aria-label="Close canvas">
            <X className="h-4 w-4" />
          </button>
        </div>
        <div className="min-h-0 overflow-auto px-6 py-4">
          {item.kind === "chart" ? (
            <ChartCard spec={item.spec} height={height} expanded />
          ) : (
            <pre className="whitespace-pre-wrap font-mono text-sm text-fg">{item.text}</pre>
          )}
        </div>
      </div>
    </div>
  );
}
