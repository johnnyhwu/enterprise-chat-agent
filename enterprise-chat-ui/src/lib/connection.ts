// SSE reconnect policy + the inline connection notice shown above the composer. Pure.

import type { ConnState } from "@/store/store";

/** Failed attempts after which we stop saying "resuming…" and offer a manual Reconnect. */
export const DISCONNECTED_AFTER = 3;

const BACKOFF_MS = [1000, 2000, 5000, 15000] as const;

/** Exponential-ish backoff: 1s → 2s → 5s → 15s (cap) for the Nth consecutive failure (1-based). */
export function backoffDelay(attempt: number): number {
  const i = Math.min(BACKOFF_MS.length - 1, Math.max(0, Math.floor(attempt) - 1));
  return BACKOFF_MS[i];
}

export interface ConnectionNotice {
  tone: "warn" | "error";
  text: string;
  /** Offer the manual "Reconnect" button. */
  action: boolean;
}

/**
 * - live / no session → nothing
 * - ≥ DISCONNECTED_AFTER consecutive failures → "Disconnected" + Reconnect (busy or not:
 *   new replies won't arrive until the stream is back)
 * - stream dropped while a turn is running → "Connection interrupted — resuming…"
 * - initial "connecting" on an idle session is normal and not announced
 */
export function connectionNotice(input: { conn: ConnState; attempts: number; busy: boolean; hasSession: boolean }): ConnectionNotice | null {
  const { conn, attempts, busy, hasSession } = input;
  if (!hasSession || conn === "live") return null;
  if (attempts >= DISCONNECTED_AFTER) {
    return { tone: "error", text: "Disconnected — live updates are paused.", action: true };
  }
  if (busy && (conn === "reconnecting" || attempts > 0)) {
    return { tone: "warn", text: "Connection interrupted — resuming…", action: false };
  }
  return null;
}
