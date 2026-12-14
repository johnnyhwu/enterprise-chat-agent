import { create } from "zustand";
import type {
  UploadLaneMeta,
  Citation,
  Health,
  HitlPrompt,
  InjectionMode,
  Me,
  PendingItem,
  Session,
  Tree,
  Usage,
  AttachmentStatus,
} from "@/api/types";
import type { ChartSpec } from "@/lib/chart";
import { defaultTurnOptions, type TurnOptions } from "@/lib/turnOptions";
import { NARROW_MAX } from "@/lib/interaction";

export type ToolStatus =
  | "started"
  | "awaiting_approval" // Plan Mode: held until the user approves / rejects (not terminal)
  | "completed"
  | "error"
  | "rejected" // the user rejected the call in Plan Mode (terminal)
  | "interrupted"
  | "cancelled";

export interface LiveTool {
  id: string;
  name: string;
  status: ToolStatus;
}

export interface Notice {
  kind: "steer" | "cancel" | "attachment" | "info";
  text: string;
}

export interface LiveTurn {
  turnId: string;
  thinking: string;
  text: string;
  tools: LiveTool[];
  notices: Notice[];
  citations: Citation[];
  hitl: HitlPrompt | null;
  done: boolean;
  outcome: string | null;
  error: string | null;
  /**
   * Set once a HITL-suspended turn resumes: the live view then only carries the
   * post-approval output, and every history segment persisted so far precedes it.
   */
  resumed?: boolean;
}

export interface DomainEntry {
  agent: string;
  text: string;
  requestId: string | null;
}

export interface TurnMeta {
  model?: string;
  usage?: Usage;
  startedAt?: number;
  endedAt?: number;
}

export interface ToolTiming {
  start?: number;
  end?: number;
}

export interface Attachment {
  localId: string;
  name: string;
  size: number;
  /** Legacy route (`direct` / `docling`); lane metadata lives in `meta`. */
  route: string;
  status: AttachmentStatus;
  id?: string;
  virtualPath?: string;
  contentType?: string;
  pages?: number;
  error?: string;
  /** HTTP status of a rejected upload (e.g. 400 for a password-protected PDF). */
  errorStatus?: number;
  /** v0.3.0 lane metadata from POST /uploads. */
  meta?: UploadLaneMeta;
}

export interface SessionRt {
  lastEventId: string | null;
  tree: Tree | null;
  treeLoaded: boolean;
  /** Non-404 failure loading the session tree (shown with a Retry button). */
  loadError: string | null;
  live: Record<string, LiveTurn>;
  domain: Record<string, DomainEntry[]>;
  toolTimes: Record<string, ToolTiming>;
  meta: Record<string, TurnMeta>;
  queue: PendingItem[];
  attachments: Attachment[];
  optimistic: { content: string; turnId: string } | null;
  unread: boolean;
  editing: string | null;
  draft: string;
}

export type ConnState = "offline" | "connecting" | "live" | "reconnecting";

export interface Toast {
  id: number;
  kind: "info" | "success" | "error";
  text: string;
}

export type CanvasItem =
  | { kind: "chart"; title: string; spec: ChartSpec }
  | { kind: "text"; title: string; text: string };

export interface StoreState {
  me: Me | null;
  authError: string | null;
  health: Health | null;
  sessions: Session[];
  sessionsLoaded: boolean;
  activeSid: string | null;
  per: Record<string, SessionRt>;
  conn: ConnState;
  /** Consecutive SSE failures since the last successful open. */
  connAttempts: number;
  resumedFrom: string | null;
  sidebarOpen: boolean;
  artifactsOpen: boolean;
  artifactsVersion: number;
  queueMode: Exclude<InjectionMode, "force_steer">;
  theme: "light" | "dark";
  toasts: Toast[];
  canvas: CanvasItem | null;
  homeDraft: string;
  /** Sidebar conversation filter (in the store so an identity switch can clear it). */
  sidebarQuery: string;
  /** Per-workspace defaults sent as `client_options` on every new turn / edit. */
  turnOptions: TurnOptions;
}

export const emptyRt = (): SessionRt => ({
  lastEventId: null,
  tree: null,
  treeLoaded: false,
  loadError: null,
  live: {},
  domain: {},
  toolTimes: {},
  meta: {},
  queue: [],
  attachments: [],
  optimistic: null,
  unread: false,
  editing: null,
  draft: "",
});

const initialTheme = (): "light" | "dark" =>
  typeof document !== "undefined" && document.documentElement.classList.contains("dark") ? "dark" : "light";

const initialSidebar = (): boolean => {
  if (typeof window !== "undefined" && window.innerWidth < NARROW_MAX) return false; // overlay drawer on small screens
  try {
    const v = localStorage.getItem("enterprise-chat.sidebar");
    if (v !== null) return v === "1";
  } catch {
    /* ignore */
  }
  return typeof window === "undefined" || window.innerWidth >= NARROW_MAX;
};

export const useStore = create<StoreState>(() => ({
  me: null,
  authError: null,
  health: null,
  sessions: [],
  sessionsLoaded: false,
  activeSid: null,
  per: {},
  conn: "offline",
  connAttempts: 0,
  resumedFrom: null,
  sidebarOpen: initialSidebar(),
  artifactsOpen: false,
  artifactsVersion: 0,
  queueMode: "next_iter",
  theme: initialTheme(),
  toasts: [],
  canvas: null,
  homeDraft: "",
  sidebarQuery: "",
  turnOptions: defaultTurnOptions(),
}));

export const getState = useStore.getState;
export const setState = useStore.setState;

export function rt(sid: string): SessionRt {
  return getState().per[sid] ?? emptyRt();
}

/** Immutable update of one session's runtime state. */
export function patchRt(sid: string, fn: (prev: SessionRt) => Partial<SessionRt>): void {
  setState((s) => {
    const prev = s.per[sid] ?? emptyRt();
    return { per: { ...s.per, [sid]: { ...prev, ...fn(prev) } } };
  });
}

export function useRt(sid: string | null): SessionRt | null {
  return useStore((s) => (sid ? (s.per[sid] ?? null) : null));
}

export function useActiveSession(): Session | null {
  return useStore((s) => s.sessions.find((x) => x.id === s.activeSid) ?? null);
}

export const isBusy = (s: Session | null | undefined): boolean => !!s && (s.is_running || s.status === "running");

let toastSeq = 0;
/** At most this many toasts are visible at once (oldest dropped first). */
export const MAX_TOASTS = 3;
export const toastDuration = (kind: Toast["kind"]): number => (kind === "error" ? 6000 : 3800);

interface ToastTimer {
  handle: ReturnType<typeof setTimeout> | null;
  /** Remaining time (ms) when paused / not yet started. */
  remaining: number;
  startedAt: number;
}
const toastTimers = new Map<number, ToastTimer>();

function startToastTimer(id: number, t: ToastTimer): void {
  t.startedAt = Date.now();
  t.handle = setTimeout(() => dismissToast(id), t.remaining);
}

export function toast(text: string, kind: Toast["kind"] = "info"): void {
  const id = ++toastSeq;
  const dropped: number[] = [];
  setState((s) => {
    const kept = s.toasts.slice(-(MAX_TOASTS - 1));
    for (const t of s.toasts) if (!kept.includes(t)) dropped.push(t.id);
    return { toasts: [...kept, { id, kind, text }] };
  });
  for (const d of dropped) clearToastTimer(d);
  const timer: ToastTimer = { handle: null, remaining: toastDuration(kind), startedAt: 0 };
  toastTimers.set(id, timer);
  startToastTimer(id, timer);
}

function clearToastTimer(id: number): void {
  const t = toastTimers.get(id);
  if (t?.handle) clearTimeout(t.handle);
  toastTimers.delete(id);
}

/** Remove a toast now (close button / timer expiry). */
export function dismissToast(id: number): void {
  clearToastTimer(id);
  setState((s) => (s.toasts.some((t) => t.id === id) ? { toasts: s.toasts.filter((t) => t.id !== id) } : {}));
}

/** Freeze a toast's auto-dismiss countdown (hover / keyboard focus). */
export function pauseToast(id: number): void {
  const t = toastTimers.get(id);
  if (!t?.handle) return;
  clearTimeout(t.handle);
  t.handle = null;
  t.remaining = Math.max(0, t.remaining - (Date.now() - t.startedAt));
}

/** Resume a paused toast; it gets at least 1.5s more so it doesn't vanish the instant the pointer leaves. */
export function resumeToast(id: number): void {
  const t = toastTimers.get(id);
  if (!t || t.handle) return;
  t.remaining = Math.max(1500, t.remaining);
  startToastTimer(id, t);
}

/** Split toasts into the polite (info/success) and assertive `role="alert"` (error) live regions. */
export function toastRegions(toasts: Toast[]): { polite: Toast[]; alert: Toast[] } {
  return { polite: toasts.filter((t) => t.kind !== "error"), alert: toasts.filter((t) => t.kind === "error") };
}

/** Drop every toast and its timer (identity switch). */
export function clearToasts(): void {
  for (const id of [...toastTimers.keys()]) clearToastTimer(id);
  setState({ toasts: [] });
}
