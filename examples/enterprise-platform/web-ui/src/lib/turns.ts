import type { Citation, HitlDecision, HitlPrompt, ImageRef, NodePayload, RawCitation, PathNode, Session, ToolCallPayload, Usage } from "@/api/types";
import type { DomainEntry, LiveTurn, Notice, SessionRt, ToolStatus } from "@/store/store";

export type Block =
  | { kind: "user"; node: PathNode }
  | { kind: "upload"; node: PathNode }
  | { kind: "blocked"; node: PathNode }
  | { kind: "hitl"; node: PathNode }
  | { kind: "compaction"; node: PathNode }
  | {
      kind: "turn";
      turnId: string;
      nodes: PathNode[];
      /**
       * Tool results of the same turn that landed in a *later* block (a HITL node splits
       * a turn in two: e.g. Plan Mode approval → the approved call's result comes after).
       */
      laterResults?: PathNode[];
    };

export function normalizeCitations(raw: unknown): Citation[] {
  if (!Array.isArray(raw)) return [];
  return (raw as RawCitation[])
    .filter((c) => c && typeof c === "object")
    .map((c, i) => ({
      index: Number(c.index ?? c.number ?? (c.evidence_index !== undefined ? c.evidence_index + 1 : i + 1)),
      paragraph_index: c.paragraph_index,
      source_type: String(c.source_type ?? "source"),
      title: String(c.title ?? c.source_title ?? "Untitled source"),
      locator: String(c.locator ?? c.source_locator ?? ""),
      excerpt: c.excerpt,
      score: c.score,
    }));
}

export function groupPath(path: PathNode[]): Block[] {
  const blocks: Block[] = [];
  let cur: Extract<Block, { kind: "turn" }> | null = null;
  for (const node of path) {
    const p = node.payload;
    if (node.node_type === "user") {
      blocks.push({ kind: p.upload_notice ? "upload" : "user", node });
      cur = null;
    } else if (node.node_type === "guardrail_blocked") {
      blocks.push({ kind: "blocked", node });
      cur = null;
    } else if (node.node_type === "hitl") {
      blocks.push({ kind: "hitl", node });
      cur = null;
    } else if (node.node_type === "compaction") {
      blocks.push({ kind: "compaction", node });
    } else {
      // tool_result nodes carry no turn_id: they always belong to the open turn.
      const tid = p.turn_id;
      if (!cur || (tid && cur.turnId && cur.turnId !== tid)) {
        cur = { kind: "turn", turnId: tid ?? "", nodes: [] };
        blocks.push(cur);
      } else if (tid && !cur.turnId) cur.turnId = tid;
      cur.nodes.push(node);
    }
  }
  // Link each turn segment to tool results recorded in later segments of the same turn (O(T)).
  const laterByTurn = new Map<string, PathNode[]>();
  for (let i = blocks.length - 1; i >= 0; i--) {
    const b = blocks[i];
    if (b.kind !== "turn" || !b.turnId) continue;
    const later = laterByTurn.get(b.turnId);
    if (later?.length) b.laterResults = later;
    const own = b.nodes.filter((n) => n.node_type === "tool_result");
    if (own.length) {
      laterByTurn.set(b.turnId, later ? [...own, ...later] : own);
    }
  }
  return blocks;
}

// ---------------------------------------------------------------- image refs

const REF_STRINGS = ["display_artifact_id", "filename", "virtual_path", "media_type"] as const;
const REF_DIMS = ["orig_width", "orig_height", "disp_width", "disp_height"] as const;

/**
 * Image refs attached to a user node (`payload.image_refs`). Only the known lightweight
 * keys are kept — anything else (e.g. stray inline `data`/base64) is dropped, and entries
 * without a string `artifact_id` are ignored.
 */
export function extractImageRefs(p: NodePayload | null | undefined): ImageRef[] {
  const raw = p?.image_refs;
  if (!Array.isArray(raw)) return [];
  const out: ImageRef[] = [];
  for (const r of raw as unknown[]) {
    if (!r || typeof r !== "object") continue;
    const o = r as Record<string, unknown>;
    if (typeof o.artifact_id !== "string" || !o.artifact_id) continue;
    const ref: ImageRef = { artifact_id: o.artifact_id };
    for (const k of REF_STRINGS) if (typeof o[k] === "string" && o[k]) ref[k] = o[k] as string;
    for (const k of REF_DIMS) if (typeof o[k] === "number" && Number.isFinite(o[k]) && (o[k] as number) > 0) ref[k] = o[k] as number;
    out.push(ref);
  }
  return out;
}

// ---------------------------------------------------------------- HITL helpers

const DECISIONS: ReadonlySet<string> = new Set<HitlDecision>(["approve", "reject", "cancel"]);

/** True for a Plan Mode (`require_exec_approval`) tool-approval prompt. */
export function isApprovalPrompt(prompt: HitlPrompt): boolean {
  return prompt.kind === "tool_approval" || (prompt.tool_calls?.length ?? 0) > 0;
}

/** Mirrors the orchestrator's approval prompt (`APPROVAL_QUESTION` / `APPROVAL_OPTIONS`). */
export function approvalPrompt(calls: readonly ToolCallPayload[]): HitlPrompt {
  const names = [...new Set(calls.map((c) => c.tool_name))].sort();
  return {
    kind: "tool_approval",
    question: `Approve running ${names.join(", ")}?`,
    options: ["approve", "reject"],
    allow_free_text: true,
    tool_call_id: calls[0]?.tool_call_id,
    tool_calls: [...calls],
  };
}

export interface HitlResponseSummary {
  decision: HitlDecision | null;
  /** Badge label (`Approved` / `Rejected` / `Cancelled`), null for a plain answer. */
  label: string | null;
  /** User-supplied text worth showing (answer or feedback), if any. */
  detail: string | null;
  /** Never empty: what the history bubble shows. */
  text: string;
  /** Tool(s) a Plan Mode decision applied to, when the payload records them. */
  tool: string | null;
}

const DECISION_LABEL: Record<HitlDecision, string> = { approve: "Approved", reject: "Rejected", cancel: "Cancelled" };
// Button defaults / server placeholders that carry no information beyond the badge.
const BOILERPLATE = new Set([
  "approve",
  "approved",
  "reject",
  "rejected",
  "cancel",
  "cancelled",
  "cancelled by user",
  "rejected by user",
  "[the user cancelled this request]",
]);

/**
 * Display summary for a persisted HITL response node. Handles ask_user answers
 * (`{ answer }`), ask_user reject/cancel (`{ answer, decision, feedback? }` — `answer`
 * is then a server-side instruction, not user text) and Plan Mode approvals
 * (`{ approval, decision, feedback }`, no `answer`).
 */
export function hitlResponseSummary(p: NodePayload): HitlResponseSummary {
  const raw = typeof p.decision === "string" ? p.decision : null;
  const decision = raw && DECISIONS.has(raw) ? (raw as HitlDecision) : p.approval ? "approve" : null;
  const str = (v: unknown) => (typeof v === "string" ? v.trim() : "");
  // With an explicit reject/cancel decision `answer` is synthesized by the server.
  const userText = p.approval || (decision && decision !== "approve") ? str(p.feedback) : str(p.answer) || str(p.feedback);
  const detail = userText && !BOILERPLATE.has(userText.toLowerCase()) ? userText : null;
  const label = decision && (p.approval || decision !== "approve") ? DECISION_LABEL[decision] : null;
  const names = [
    ...(typeof p.tool_name === "string" ? [p.tool_name] : []),
    ...(Array.isArray(p.tool_names) ? (p.tool_names as unknown[]).filter((x): x is string => typeof x === "string") : []),
  ].filter(Boolean);
  const tool = names.length ? [...new Set(names)].join(", ") : null;
  return { decision, label, detail, text: detail ?? label ?? "Responded", tool };
}

export interface ToolView {
  id: string;
  name: string;
  status: ToolStatus;
  durationMs?: number;
  args?: Record<string, unknown>;
  error?: string;
}

export interface TurnView {
  turnId: string;
  live: boolean;
  running: boolean;
  thinking: string;
  text: string;
  tools: ToolView[];
  notices: Notice[];
  citations: Citation[];
  hitl: HitlPrompt | null;
  outcome: string | null;
  error: string | null;
  cancelled: boolean;
  blockedReason: string | null;
  domain: DomainEntry[];
  model?: string;
  usage?: Usage;
  elapsedMs?: number;
}

export type TurnViewRt = Pick<SessionRt, "domain" | "toolTimes" | "meta">;

function dur(rt: TurnViewRt, id: string): number | undefined {
  const t = rt.toolTimes[id];
  return t?.start !== undefined && t.end !== undefined ? Math.max(0, t.end - t.start) : undefined;
}

function telemetry(rt: TurnViewRt, turnId: string) {
  const m = rt.meta[turnId];
  return {
    model: m?.model,
    usage: m?.usage,
    elapsedMs: m?.startedAt !== undefined && m.endedAt !== undefined ? m.endedAt - m.startedAt : undefined,
  };
}

export function historyTurnView(block: Extract<Block, { kind: "turn" }>, rt: TurnViewRt, session: Session | null): TurnView {
  const calls = new Map<string, ToolCallPayload>();
  const results = new Map<string, PathNode["payload"]>();
  const thinking: string[] = [];
  let finalNode: PathNode | null = null;
  let lastText: PathNode | null = null;
  let model: string | undefined;
  let usage: Usage | undefined;
  for (const n of block.laterResults ?? []) {
    if (n.payload.tool_call_id) results.set(n.payload.tool_call_id, n.payload);
  }
  for (const n of block.nodes) {
    const p = n.payload;
    if (n.node_type === "assistant") {
      if (p.reasoning) thinking.push(p.reasoning);
      for (const c of p.tool_calls ?? []) calls.set(c.tool_call_id, c);
      if (p.text) lastText = n;
      if (p.final || p.cancelled) finalNode = n;
      if (typeof p.model === "string") model = p.model;
      if (p.usage) usage = p.usage;
    } else if (n.node_type === "tool_result" && p.tool_call_id) results.set(p.tool_call_id, p);
  }
  // Reconstruct a pending HITL prompt after a reload: the turn is parked on the user and
  // its unresolved calls are either an `ask_user` question or Plan Mode-gated calls.
  let hitl: HitlPrompt | null = null;
  const waiting = session?.status === "waiting_hitl" && session.active_turn_id === block.turnId && !finalNode;
  const unresolved = waiting ? [...calls.values()].filter((c) => !results.has(c.tool_call_id)) : [];
  const ask = unresolved.find((c) => c.tool_name === "ask_user");
  const gated = ask ? [] : unresolved;
  if (ask) {
    const a = ask.arguments as Partial<HitlPrompt>;
    hitl = {
      kind: "question",
      question: String(a.question ?? ""),
      options: Array.isArray(a.options) ? a.options.map(String) : [],
      allow_free_text: a.allow_free_text ?? true,
      tool_call_id: ask.tool_call_id,
    };
  } else if (gated.length) {
    hitl = approvalPrompt(gated);
  }
  const gatedIds = new Set(gated.map((c) => c.tool_call_id));
  const tools: ToolView[] = [...calls.values()].map((c) => {
    const r = results.get(c.tool_call_id);
    let status: ToolStatus = !r
      ? "started"
      : r.metadata?.rejected
        ? "rejected"
        : r.metadata?.synthetic
          ? "interrupted"
          : r.is_error
            ? "error"
            : "completed";
    if (!r && gatedIds.has(c.tool_call_id)) status = "awaiting_approval";
    else if (!r && finalNode) status = finalNode.payload.cancelled ? "cancelled" : "interrupted";
    return {
      id: c.tool_call_id,
      name: c.tool_name,
      status,
      durationMs: dur(rt, c.tool_call_id),
      args: c.arguments,
      error: r?.is_error && typeof r.content === "string" ? r.content : undefined,
    };
  });
  const answer = finalNode ?? lastText;
  const fp = answer?.payload ?? {};
  const tel = telemetry(rt, block.turnId);
  return {
    turnId: block.turnId,
    live: false,
    running: false,
    thinking: thinking.join("\n\n"),
    text: fp.cancelled ? "" : (fp.text ?? ""),
    tools,
    notices: [],
    citations: normalizeCitations(fp.citations),
    hitl,
    outcome: fp.outcome ?? (fp.cancelled ? "cancelled" : null),
    error: null,
    cancelled: !!fp.cancelled,
    blockedReason: null,
    domain: rt.domain[block.turnId] ?? [],
    model: model ?? tel.model,
    usage: usage ?? tel.usage,
    elapsedMs: tel.elapsedMs,
  };
}

/**
 * Whether a user message node can be edited/forked.
 * Every non-injected user message is editable — including the first one of the session
 * (`parent_id: null`): the backend forks a new root branch for it.
 */
export function canEditUserNode(node: Pick<PathNode, "parent_id" | "payload">): boolean {
  return !node.payload.injected;
}

/**
 * History turn segments that the live view of the same turn supersedes (A6).
 *
 * A live turn normally replaces its (partially) persisted segments. Once the turn was
 * split by a HITL node and resumed, however, the segments *before* the last HITL node are
 * final history and must keep rendering above the HITL bubble; only the trailing segment
 * (if any) is still owned by the live view. A `resumed` live turn has been reset to carry
 * only the post-HITL output, so nothing persisted so far is superseded.
 */
export function supersededSegments(blocks: readonly Block[], live: Readonly<Record<string, LiveTurn>>): Set<Block> {
  const lastHitl = new Map<string, number>();
  let openTurn = "";
  blocks.forEach((b, i) => {
    if (b.kind === "turn") openTurn = b.turnId;
    else if (b.kind === "hitl") {
      const tid = b.node.payload.turn_id || openTurn;
      if (tid) lastHitl.set(tid, i);
    } else if (b.kind === "user") openTurn = "";
  });
  const hidden = new Set<Block>();
  blocks.forEach((b, i) => {
    if (b.kind !== "turn" || !b.turnId) return;
    const lt = live[b.turnId];
    if (!lt || lt.resumed) return;
    if (i < (lastHitl.get(b.turnId) ?? -1)) return;
    hidden.add(b);
  });
  return hidden;
}

/** Tool-call ids already shown by the rendered (persisted) segments of a turn. */
export function persistedToolIds(blocks: readonly Block[], turnId: string, hidden: ReadonlySet<Block>): Set<string> {
  const ids = new Set<string>();
  for (const b of blocks) {
    if (b.kind !== "turn" || b.turnId !== turnId || hidden.has(b)) continue;
    for (const n of b.nodes) for (const c of n.payload.tool_calls ?? []) ids.add(c.tool_call_id);
  }
  return ids;
}

export function liveTurnView(lt: LiveTurn, rt: TurnViewRt, skipToolIds?: ReadonlySet<string>): TurnView {
  const tel = telemetry(rt, lt.turnId);
  return {
    turnId: lt.turnId,
    live: true,
    running: !lt.done,
    thinking: lt.thinking,
    text: lt.text,
    tools: lt.tools.filter((t) => !skipToolIds?.has(t.id)).map((t) => ({ ...t, durationMs: dur(rt, t.id) })),
    notices: lt.notices,
    citations: lt.citations,
    hitl: lt.hitl,
    outcome: lt.outcome,
    error: lt.outcome === "blocked" ? null : lt.error,
    cancelled: lt.outcome === "cancelled",
    blockedReason: lt.outcome === "blocked" ? lt.error : null,
    domain: rt.domain[lt.turnId] ?? [],
    model: tel.model,
    usage: tel.usage,
    elapsedMs: tel.elapsedMs,
  };
}

// ---------------------------------------------------------------- pending HITL selector

/**
 * The prompt the session is currently parked on (`waiting_hitl`), or null. Prefers the
 * live SSE prompt; after a reload falls back to the reconstruction `historyTurnView`
 * does from the persisted tree. Shared by the Composer (answer routing) and MessageList.
 */
export function pendingHitl(rt: SessionRt | null | undefined, session: Session | null | undefined): HitlPrompt | null {
  if (!rt || !session || session.status !== "waiting_hitl" || !session.active_turn_id) return null;
  const turnId = session.active_turn_id;
  const live = rt.live[turnId];
  if (live?.hitl) return live.hitl;
  const path = rt.tree?.active_path ?? [];
  if (!path.length) return null;
  const segs = groupPath(path).filter((b): b is Extract<Block, { kind: "turn" }> => b.kind === "turn" && b.turnId === turnId);
  for (let i = segs.length - 1; i >= 0; i--) {
    const h = historyTurnView(segs[i], rt, session).hitl;
    if (h) return h;
  }
  return null;
}

/**
 * True when a composer submit can be delivered as the answer to `prompt`: an `ask_user`
 * question that accepts free text. Plan Mode approvals are decided on the card only.
 */
export function canAnswerFromComposer(prompt: HitlPrompt | null | undefined): prompt is HitlPrompt {
  return !!prompt && !isApprovalPrompt(prompt) && prompt.allow_free_text !== false;
}
