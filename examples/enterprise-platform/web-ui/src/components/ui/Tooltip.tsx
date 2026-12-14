import type { ReactNode } from "react";

/**
 * Lightweight CSS tooltip (no portal) for icon buttons.
 * - Shows on real hover only (`hover:hover`), so iOS's sticky post-tap `:hover` never pins it.
 * - Shows on keyboard focus (`:focus-visible`) and hides on blur; a tap/click focus is not
 *   `:focus-visible`, so touch users never get a stuck tooltip.
 */
export function Tip({ label, children, side = "bottom" }: { label: string; children: ReactNode; side?: "top" | "bottom" }) {
  return (
    <span className="group/tip relative inline-flex">
      {children}
      <span
        role="tooltip"
        className={
          "pointer-events-none absolute left-1/2 z-50 -translate-x-1/2 whitespace-nowrap rounded-md bg-fg px-2 py-1 text-2xs font-medium text-bg opacity-0 shadow transition-opacity [@media(hover:hover)]:delay-300 [@media(hover:hover)]:group-hover/tip:opacity-100 group-has-[:focus-visible]/tip:opacity-100 " +
          (side === "bottom" ? "top-full mt-1.5" : "bottom-full mb-1.5")
        }
      >
        {label}
      </span>
    </span>
  );
}
