// Pure tool-status helpers shared by the SSE reducer and history reconstruction.

import type { ToolStatus, ToolTiming } from "@/store/store";

const KNOWN: ReadonlySet<string> = new Set<ToolStatus>([
  "started",
  "awaiting_approval",
  "completed",
  "error",
  "rejected",
  "interrupted",
  "cancelled",
]);

/** Statuses after which a tool call can no longer change (its duration is final). */
const TERMINAL: ReadonlySet<string> = new Set(["completed", "done", "error", "rejected", "interrupted", "cancelled"]);

export const isTerminalToolStatus = (status: string): boolean => TERMINAL.has(status);

/** Normalise a wire status (`done` is an alias of `completed`; unknown → `started`). */
export function toToolStatus(status: string): ToolStatus {
  if (status === "done") return "completed";
  return KNOWN.has(status) ? (status as ToolStatus) : "started";
}

/**
 * Timing transition for one `tool_status` event.
 * `started` (re)starts the clock — an approved call starts only after the user decides;
 * terminal statuses stop it; non-terminal ones (`awaiting_approval`) leave it untouched.
 */
export function nextToolTiming(prev: ToolTiming | undefined, status: string, at: number): ToolTiming {
  if (status === "started") return { start: at };
  if (isTerminalToolStatus(status)) return { ...prev, end: at };
  return { ...prev };
}
