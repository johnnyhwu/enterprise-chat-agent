// Turn Options: the user's per-workspace defaults that become `client_options` on every
// new turn (POST /messages, POST /edit). Pure helpers — no React, no store.
//
// Domain agents are stored as a *disabled* list so that an agent AAA grants later is
// enabled by default, and anything AAA does not grant is never shown or sent.

import type { ClientOptions, DomainAgentCap, ResponseStyle, TurnMode } from "@/api/types";

export interface TkmsSpace {
  id: string;
  label: string;
  hint: string;
}

/** Mirrors the backend TKMS catalogue (`DEFAULT_TKMS_DOCUMENTS`). */
export const TKMS_SPACES: readonly TkmsSpace[] = [
  { id: "policy:general", label: "General Policy", hint: "Company-wide policies, travel & expenses" },
  { id: "policy:hr", label: "HR Policy", hint: "Leave, benefits, hiring & conduct" },
  { id: "finance:reporting", label: "Finance Reporting", hint: "Budgets, close calendar & reporting rules" },
  { id: "it:guides", label: "IT Guides", hint: "Accounts, devices, access & how-tos" },
  { id: "ops:runbooks", label: "Ops Runbooks", hint: "Incident response & operational procedures" },
];

const TKMS_IDS: ReadonlySet<string> = new Set(TKMS_SPACES.map((s) => s.id));

export const TURN_MODES: readonly { id: TurnMode; label: string; hint: string }[] = [
  { id: "standard", label: "Standard", hint: "Balanced reasoning, tools and sources" },
  { id: "fast", label: "Fast", hint: "Quick answers with fewer tool calls" },
  { id: "deep", label: "Deep", hint: "Thorough multi-step research and analysis" },
  { id: "chat_only", label: "Chat only", hint: "Direct conversation without search or tools" },
];

export const RESPONSE_STYLES: readonly { id: ResponseStyle; label: string; hint: string }[] = [
  { id: "default", label: "Default", hint: "Natural, complete answers" },
  { id: "concise", label: "Concise", hint: "Short and to the point" },
  { id: "executive", label: "Executive", hint: "Bottom line first, key figures, next steps" },
];

export interface TurnOptions {
  mode: TurnMode;
  tkmsSpaces: string[];
  disabledAgents: string[];
  requireExecApproval: boolean;
  responseStyle: ResponseStyle;
}

export const defaultTurnOptions = (): TurnOptions => ({
  mode: "standard",
  tkmsSpaces: TKMS_SPACES.map((s) => s.id),
  disabledAgents: [],
  requireExecApproval: false,
  responseStyle: "default",
});

const isMode = (v: unknown): v is TurnMode => TURN_MODES.some((m) => m.id === v);
const isStyle = (v: unknown): v is ResponseStyle => RESPONSE_STYLES.some((s) => s.id === v);
const strList = (v: unknown): string[] | null =>
  Array.isArray(v) ? [...new Set(v.filter((x): x is string => typeof x === "string"))] : null;

/**
 * Coerce arbitrary (persisted, possibly stale or tampered) data into valid options.
 * `agents`, when given, prunes disabled agents to those AAA currently grants.
 */
export function sanitizeTurnOptions(raw: unknown, agents?: readonly DomainAgentCap[]): TurnOptions {
  const d = defaultTurnOptions();
  const o = raw && typeof raw === "object" ? (raw as Record<string, unknown>) : {};
  const spaces = strList(o.tkmsSpaces);
  // A selection persisted against an older catalogue (ids the backend no longer has)
  // would silently narrow search to whatever happens to overlap: reset it to "all".
  const stale = spaces?.some((id) => !TKMS_IDS.has(id)) ?? false;
  let disabled = strList(o.disabledAgents) ?? d.disabledAgents;
  if (agents) {
    const granted = new Set(agents.map((a) => a.name));
    disabled = disabled.filter((n) => granted.has(n));
  }
  return {
    mode: isMode(o.mode) ? o.mode : d.mode,
    // keep catalogue order; an explicit [] (search disabled) is preserved
    tkmsSpaces: spaces && !stale ? TKMS_SPACES.map((s) => s.id).filter((id) => spaces.includes(id)) : d.tkmsSpaces,
    disabledAgents: disabled,
    requireExecApproval: typeof o.requireExecApproval === "boolean" ? o.requireExecApproval : d.requireExecApproval,
    responseStyle: isStyle(o.responseStyle) ? o.responseStyle : d.responseStyle,
  };
}

/** True when every catalogue space is selected (i.e. knowledge search is unrestricted). */
export function allTkmsSpacesSelected(spaces: readonly string[]): boolean {
  const sel = new Set(spaces);
  return TKMS_SPACES.every((s) => sel.has(s.id));
}

/**
 * Wire payload. Only agents AAA granted are ever listed in `disabled_agents`.
 *
 * `tkms_spaces`: omitted when every space is selected (unrestricted — the server
 * searches all spaces the caller is granted), a subset narrows the search, and `[]`
 * disables knowledge search for the turn.
 */
export function toClientOptions(opts: TurnOptions, agents: readonly DomainAgentCap[]): ClientOptions {
  const granted = new Set(agents.map((a) => a.name));
  const out: ClientOptions = {
    mode: opts.mode,
    disabled_agents: opts.disabledAgents.filter((n) => granted.has(n)),
    require_exec_approval: opts.requireExecApproval,
    response_style: opts.responseStyle,
  };
  if (!allTkmsSpacesSelected(opts.tkmsSpaces)) {
    out.tkms_spaces = TKMS_SPACES.map((s) => s.id).filter((id) => opts.tkmsSpaces.includes(id));
  }
  return out;
}

/** Number of active sources (knowledge spaces + enabled domain agents). */
export function activeSourceCount(opts: TurnOptions, agents: readonly DomainAgentCap[]): number {
  const off = new Set(opts.disabledAgents);
  return opts.tkmsSpaces.filter((id) => TKMS_IDS.has(id)).length + agents.filter((a) => !off.has(a.name)).length;
}

export function isDefaultTurnOptions(opts: TurnOptions): boolean {
  const d = defaultTurnOptions();
  return (
    opts.mode === d.mode &&
    opts.responseStyle === d.responseStyle &&
    opts.requireExecApproval === d.requireExecApproval &&
    opts.disabledAgents.length === 0 &&
    allTkmsSpacesSelected(opts.tkmsSpaces)
  );
}

// ---------------------------------------------------------------- persistence (per workspace identity)

const KEY_PREFIX = "enterprise-chat.turnOptions.v1";
export const turnOptionsKey = (userId: string | null | undefined): string => `${KEY_PREFIX}:${userId ?? "anonymous"}`;

export function loadTurnOptions(userId: string | null | undefined, agents?: readonly DomainAgentCap[]): TurnOptions {
  try {
    const raw = localStorage.getItem(turnOptionsKey(userId));
    return sanitizeTurnOptions(raw ? JSON.parse(raw) : null, agents);
  } catch {
    return sanitizeTurnOptions(null, agents);
  }
}

export function saveTurnOptions(userId: string | null | undefined, opts: TurnOptions): void {
  try {
    localStorage.setItem(turnOptionsKey(userId), JSON.stringify(opts));
  } catch {
    /* private mode / quota — options still apply for this tab */
  }
}
