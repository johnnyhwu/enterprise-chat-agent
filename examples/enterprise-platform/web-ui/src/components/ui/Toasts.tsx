import { CheckCircle2, Info, X, XCircle } from "lucide-react";
import clsx from "clsx";
import { dismissToast, pauseToast, resumeToast, toastRegions, useStore, type Toast } from "@/store/store";

function ToastItem({ t }: { t: Toast }) {
  return (
    <div
      className={clsx(
        "pointer-events-auto flex w-full items-start gap-2 rounded-xl border py-2 pl-3.5 pr-1.5 text-sm shadow-float animate-fadeIn sm:w-auto sm:max-w-md",
        "border-line bg-elev text-fg shadow-black/10 dark:shadow-black/40",
      )}
      onMouseEnter={() => pauseToast(t.id)}
      onMouseLeave={() => resumeToast(t.id)}
      onFocus={() => pauseToast(t.id)}
      onBlur={(e) => {
        if (!e.currentTarget.contains(e.relatedTarget as Node | null)) resumeToast(t.id);
      }}
    >
      {t.kind === "success" ? (
        <CheckCircle2 className="mt-px h-4 w-4 shrink-0 text-emerald-500" aria-hidden />
      ) : t.kind === "error" ? (
        <XCircle className="mt-px h-4 w-4 shrink-0 text-red-500" aria-hidden />
      ) : (
        <Info className="mt-px h-4 w-4 shrink-0 text-accent" aria-hidden />
      )}
      <span className="min-w-0 flex-1 break-words">{t.text}</span>
      <button type="button" className="icon-btn -my-0.5 h-6 w-6 shrink-0" aria-label="Dismiss" onClick={() => dismissToast(t.id)}>
        <X className="h-3.5 w-3.5" aria-hidden />
      </button>
    </div>
  );
}

/**
 * Both live regions stay mounted so screen readers register them before content
 * arrives (regions inserted with their text already present are often skipped).
 */
export function Toasts() {
  const toasts = useStore((s) => s.toasts);
  const { polite, alert } = toastRegions(toasts);
  return (
    <div className="pointer-events-none fixed inset-x-0 bottom-[calc(7rem+env(safe-area-inset-bottom))] z-[100] flex flex-col items-center gap-2 px-4">
      <div aria-live="polite" aria-atomic="false" className="flex w-[calc(100vw-2rem)] flex-col items-center gap-2 sm:w-auto">
        {polite.map((t) => (
          <ToastItem key={t.id} t={t} />
        ))}
      </div>
      <div role="alert" aria-atomic="false" className="flex w-[calc(100vw-2rem)] flex-col items-center gap-2 sm:w-auto">
        {alert.map((t) => (
          <ToastItem key={t.id} t={t} />
        ))}
      </div>
    </div>
  );
}
