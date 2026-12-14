// Pure interaction-state helpers for the composer, queue, HITL card and sidebar.
// Components stay thin; these rules are unit-tested without a DOM.

import type { HitlPrompt, InjectionMode, Session } from "@/api/types";
import { canAnswerFromComposer, isApprovalPrompt } from "./turns";

// ------------------------------------------------------------------ queue mode labels

/** Plain-language labels shared by the composer queue menu, QueueRow and history bubbles. */
export const QUEUE_MODE_LABEL: Record<InjectionMode, string> = {
  next_iter: "Next step",
  after_turn: "After this turn",
  force_steer: "Steer now",
};

export const QUEUE_MODE_HINT: Record<Exclude<InjectionMode, "force_steer">, string> = {
  next_iter: "Included at the next step",
  after_turn: "Sent after the current response",
};

export function queueModeLabel(mode: string | null | undefined): string {
  return (mode && QUEUE_MODE_LABEL[mode as InjectionMode]) || mode || "";
}

// ------------------------------------------------------------------ lock (running / waiting_hitl)

export interface LockState {
  /** Edit, branch switching and similar history-rewriting actions are unavailable. */
  locked: boolean;
  busy: boolean;
  waiting: boolean;
  /** Why the actions are disabled (tooltip / title), null when unlocked. */
  reason: string | null;
}

export function lockState(session: Session | null | undefined): LockState {
  const busy = !!session && (session.is_running || session.status === "running");
  const waiting = session?.status === "waiting_hitl";
  const locked = busy || waiting;
  return {
    locked,
    busy,
    waiting,
    reason: waiting
      ? "Finish or cancel the pending request first"
      : busy
        ? "Available when the agent finishes"
        : null,
  };
}

// ------------------------------------------------------------------ composer controls

export interface ComposerControlsInput {
  busy: boolean;
  waiting: boolean;
  hasText: boolean;
  /** The parked prompt (when waiting), used to route Enter to the answer. */
  hitl?: HitlPrompt | null;
}

export interface ComposerControls {
  /** Stop/Cancel is rendered whenever a turn is running or parked — even while typing. */
  showStop: boolean;
  stopLabel: string;
  /** Stop is the primary (filled) control only when there's nothing to send. */
  stopPrimary: boolean;
  showSend: boolean;
  /** What the send button does. */
  sendAction: "send" | "queue" | "answer";
  sendLabel: string;
  showSteer: boolean;
  /** Queue-mode chooser next to the queue button. */
  showQueueMode: boolean;
  placeholder: string;
}

export function composerControls({ busy, waiting, hasText, hitl }: ComposerControlsInput): ComposerControls {
  const active = busy || waiting;
  const answer = waiting && canAnswerFromComposer(hitl);
  const sendAction: ComposerControls["sendAction"] = !active ? "send" : answer ? "answer" : "queue";
  let placeholder = "Write a message…";
  if (waiting) {
    if (answer) placeholder = "Type your answer — Enter sends it to the agent";
    else if (hitl && isApprovalPrompt(hitl)) placeholder = "Approve or reject above — messages here wait in the queue";
    else if (hitl) placeholder = "Pick an option above — messages here wait in the queue";
    else placeholder = "Waiting for your input above — messages here wait in the queue";
  } else if (busy) placeholder = "Add a follow-up…";
  return {
    showStop: active,
    stopLabel: waiting ? "Cancel this turn" : "Stop generating",
    stopPrimary: active && !hasText,
    showSend: !active || hasText,
    sendAction,
    sendLabel: sendAction === "send" ? "Send" : sendAction === "answer" ? "Send answer" : "Add to queue",
    showSteer: busy && hasText,
    showQueueMode: active && hasText && sendAction === "queue",
    placeholder,
  };
}

// ------------------------------------------------------------------ one-shot inline edit guard

export interface EditGuard {
  /** Arm the guard when an edit session starts. */
  start(): void;
  /**
   * End the edit session once. Later calls (e.g. the `blur` fired when the input unmounts
   * right after Enter / Escape) are ignored. Returns true when this call ended the session.
   */
  finish(commit: boolean, value: string, original: string, onCommit: (v: string) => void): boolean;
  readonly active: boolean;
}

export function createEditGuard(): EditGuard {
  let done = true;
  return {
    start() {
      done = false;
    },
    finish(commit, value, original, onCommit) {
      if (done) return false;
      done = true;
      const v = value.trim();
      if (commit && v && v !== original) onCommit(v);
      return true;
    },
    get active() {
      return !done;
    },
  };
}

// ------------------------------------------------------------------ HITL card layout

export type HitlVariant = "approval" | "choices" | "single" | "open";

export interface HitlLayout {
  variant: HitlVariant;
  /** Option buttons for questions (each sends its own text). */
  options: string[];
  /** Label of the primary button in choose mode, or null when options are the buttons. */
  primaryLabel: string | null;
  /** Free-text entry allowed (secondary "Other answer…" / feedback). */
  allowFreeText: boolean;
  /** Start with the textarea open (open-ended question). */
  initialMode: "choose" | "feedback";
  /** Submit label in feedback mode. */
  submitLabel: string;
  /** Label of the button that ends the turn. */
  stopLabel: string;
  /** Label of the button that opens feedback mode (null when not offered). */
  feedbackLabel: string | null;
}

export function hitlLayout(prompt: HitlPrompt): HitlLayout {
  if (isApprovalPrompt(prompt)) {
    return {
      variant: "approval",
      options: [],
      primaryLabel: "Approve",
      allowFreeText: true,
      initialMode: "choose",
      submitLabel: "Reject & let agent adjust",
      stopLabel: "Cancel turn",
      feedbackLabel: "Reject…",
    };
  }
  const options = [...new Set((prompt.options ?? []).map((o) => String(o)).filter((o) => o.trim()))];
  const freeText = prompt.allow_free_text !== false;
  if (options.length === 0) {
    // An open question: the textarea *is* the answer. Even with allow_free_text=false
    // (malformed prompt) we never trap the user without a way to reply.
    return {
      variant: "open",
      options,
      primaryLabel: null,
      allowFreeText: true,
      initialMode: "feedback",
      submitLabel: "Send answer",
      stopLabel: "Stop",
      feedbackLabel: null,
    };
  }
  return {
    variant: options.length === 1 ? "single" : "choices",
    options,
    primaryLabel: options.length === 1 ? options[0] : null,
    allowFreeText: freeText,
    initialMode: "choose",
    submitLabel: "Send answer",
    stopLabel: "Stop",
    feedbackLabel: freeText ? "Other answer…" : null,
  };
}

/** Argument keys whose (string) value is the thing the user actually approves. */
const SALIENT_KEYS = ["code", "command", "cmd", "script", "sql", "query", "path", "url"] as const;

export interface ApprovalArgs {
  /** The salient field shown verbatim (real line breaks), if any. */
  primary: { key: string; value: string } | null;
  /** The remaining arguments. */
  rest: Record<string, unknown>;
  /** One-line summary for the call header. */
  summary: string | null;
}

export function splitApprovalArgs(args: Record<string, unknown> | null | undefined): ApprovalArgs {
  const a = args ?? {};
  const key = SALIENT_KEYS.find((k) => typeof a[k] === "string" && (a[k] as string).trim());
  const rest: Record<string, unknown> = { ...a };
  let primary: ApprovalArgs["primary"] = null;
  if (key) {
    primary = { key, value: a[key] as string };
    delete rest[key];
  }
  let summary: string | null = null;
  const lead = primary?.value ?? Object.values(a).find((v): v is string => typeof v === "string" && !!v.trim()) ?? null;
  if (lead) {
    const s = lead.trim().replace(/\s+/g, " ");
    summary = s.length > 72 ? `${s.slice(0, 69)}…` : s;
  }
  const lang = typeof a.language === "string" ? a.language : typeof a.lang === "string" ? a.lang : null;
  if (lang && summary) summary = `${lang} · ${summary}`;
  return { primary, rest, summary };
}

// ------------------------------------------------------------------ sidebar counters

export interface SidebarCounts {
  /** Sessions other than the active one whose agent is running. */
  bgRunning: number;
  /** Sessions other than the active one parked on the user (most recent first). */
  bgWaiting: Session[];
}

export function sidebarCounts(sessions: readonly Session[], activeSid: string | null): SidebarCounts {
  const others = sessions.filter((s) => s.id !== activeSid);
  return {
    bgRunning: others.filter((s) => s.status !== "waiting_hitl" && (s.is_running || s.status === "running")).length,
    bgWaiting: others
      .filter((s) => s.status === "waiting_hitl")
      .sort((a, b) => (b.updated_at ?? "").localeCompare(a.updated_at ?? "")),
  };
}

/** Viewports narrower than this use the overlay drawer (matches Tailwind `md`). */
export const NARROW_MAX = 768;
/** `matchMedia` query matching exactly the viewports below Tailwind's `md` breakpoint. */
export const NARROW_QUERY = `(max-width: ${NARROW_MAX - 1}px)`;

export function isNarrowViewport(): boolean {
  return typeof window !== "undefined" && window.innerWidth < NARROW_MAX;
}

/** Respect `prefers-reduced-motion: reduce` for programmatic smooth scrolls. */
export function scrollBehavior(): ScrollBehavior {
  return typeof window !== "undefined" && window.matchMedia?.("(prefers-reduced-motion: reduce)").matches
    ? "auto"
    : "smooth";
}
