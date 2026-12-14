// All side effects live here: REST calls, the SSE connection, polling and uploads.
//
// State model
//   * history = GET /nodes (persisted, append-only session tree — the source of truth)
//   * live    = SSE events for turns not yet terminal in the tree
//   * exactly one EventSource (the active session); every session remembers its own
//     Last-Event-ID so switching back replays exactly the events that were missed.

import { api, ApiError, setToken, streamUrl } from "@/api/client";
import type { HitlDecision, HitlPrompt, InjectionMode, Session, StreamEvent, Tree, Usage } from "@/api/types";
import { backoffDelay, DISCONNECTED_AFTER } from "@/lib/connection";
import { titleFromPrompt } from "@/lib/format";
import { uploadLane } from "@/lib/uploads";
import { isNarrowViewport } from "@/lib/interaction";
import { normalizeCitations } from "@/lib/turns";
import { isTerminalToolStatus, nextToolTiming, toToolStatus } from "@/lib/toolStatus";
import { defaultTurnOptions, loadTurnOptions, saveTurnOptions, toClientOptions, type TurnOptions } from "@/lib/turnOptions";
import {
  emptyRt,
  getState,
  isBusy,
  patchRt,
  rt,
  setState,
  toast,
  clearToasts,
  type Attachment,
  type LiveTurn,
  type TurnMeta,
} from "./store";

const errMsg = (e: unknown): string => (e instanceof Error ? e.message : String(e));

// ============================================================================ bootstrap & identity

let pollTimer: ReturnType<typeof setInterval> | null = null;
let bootGen = 0;

/**
 * Wipe everything that belongs to the previous identity: sessions, per-session
 * drafts, the home composer draft, sidebar search, open canvas / artifacts drawer,
 * toasts and SSE retry counters. Nothing may leak across users.
 */
export function resetIdentityState(): void {
  clearToasts();
  setState({
    me: null,
    authError: null,
    sessions: [],
    sessionsLoaded: false,
    activeSid: null,
    per: {},
    homeDraft: "",
    sidebarQuery: "",
    canvas: null,
    artifactsOpen: false,
    connAttempts: 0,
    resumedFrom: null,
    turnOptions: defaultTurnOptions(),
  });
}

export async function bootstrap(): Promise<void> {
  const gen = ++bootGen;
  closeStream();
  if (refreshTimer) clearTimeout(refreshTimer);
  refreshTimer = null;
  resetIdentityState();
  void api.health().then((health) => setState({ health }));
  try {
    const me = await api.me();
    if (gen !== bootGen) return;
    // Per-workspace Turn Options, pruned to the domain agents AAA grants this identity.
    setState({ me, turnOptions: loadTurnOptions(me.user_id, me.capabilities.domain_agents) });
  } catch (e) {
    if (gen === bootGen) setState({ authError: errMsg(e) });
    return;
  }
  await loadSessions().catch((e) => toast(errMsg(e), "error"));
  if (gen !== bootGen) return;
  const restore = sessionStorage.getItem("enterprise-chat.activeSid");
  const sessions = getState().sessions;
  if (restore && sessions.some((s) => s.id === restore)) await selectSession(restore);
  if (!pollTimer) pollTimer = setInterval(poll, 3000);
}

export async function switchIdentity(token: string): Promise<void> {
  setToken(token);
  sessionStorage.removeItem("enterprise-chat.activeSid");
  await bootstrap();
  const me = getState().me;
  if (me) toast(`Signed in as ${me.display_name}`, "success");
}

async function poll(): Promise<void> {
  if (!getState().me || document.hidden) return;
  try {
    await loadSessions();
    const sid = getState().activeSid;
    if (sid && isBusy(getState().sessions.find((s) => s.id === sid))) void refreshQueue(sid);
  } catch {
    /* transient */
  }
}

// ============================================================================ sessions

function sameSession(a: Session, b: Session): boolean {
  return (
    a.id === b.id &&
    a.title === b.title &&
    a.status === b.status &&
    a.is_running === b.is_running &&
    a.active_turn_id === b.active_turn_id &&
    a.updated_at === b.updated_at
  );
}

export async function loadSessions(): Promise<void> {
  const gen = bootGen;
  const prev = new Map(getState().sessions.map((s) => [s.id, s]));
  const { sessions } = await api.listSessions(100);
  // The identity changed while this request was in flight: never leak the previous
  // user's sidebar into the new identity.
  if (gen !== bootGen) return;
  const { sessions: curList, sessionsLoaded } = getState();
  const curMap = new Map(curList.map((s) => [s.id, s]));
  const merged = sessions.map((s) => {
    const cur = curMap.get(s.id);
    return cur && sameSession(cur, s) ? cur : s;
  });
  const unchanged =
    sessionsLoaded &&
    merged.length === curList.length &&
    merged.every((s, i) => s === curList[i]);
  if (!unchanged) {
    setState({ sessions: merged, sessionsLoaded: true });
  }
  const active = getState().activeSid;
  for (const s of merged) {
    const old = prev.get(s.id);
    if (!old || (old.status === s.status && old.is_running === s.is_running)) continue;
    if (s.id === active) void refreshTree(s.id);
    else if (!isBusy(s)) patchRt(s.id, () => ({ unread: true }));
  }
}

function upsertSession(session: Session): void {
  setState((st) => {
    const idx = st.sessions.findIndex((s) => s.id === session.id);
    if (idx < 0) return { sessions: [session, ...st.sessions] };
    const next = st.sessions.slice();
    next[idx] = { ...next[idx], ...session };
    return { sessions: next };
  });
}

export function newConversation(): void {
  closeStream();
  sessionStorage.removeItem("enterprise-chat.activeSid");
  setState({ activeSid: null, artifactsOpen: false, connAttempts: 0 });
  if (isNarrowViewport()) setState({ sidebarOpen: false });
}

async function createSession(title: string, draft = ""): Promise<string> {
  const gen = bootGen;
  const session = await api.createSession(title);
  if (gen !== bootGen) return session.id;
  // Seed the new session's draft with the typed prompt: if the first send then fails,
  // the composer (which now shows this session) still holds what the user typed.
  setState((st) => ({ per: { ...st.per, [session.id]: { ...emptyRt(), treeLoaded: true, draft } } }));
  upsertSession(session);
  return session.id;
}

export async function selectSession(sid: string): Promise<void> {
  if (getState().activeSid === sid && getState().per[sid]?.treeLoaded) return;
  setState({ activeSid: sid, connAttempts: 0 });
  if (getState().per[sid]?.loadError) patchRt(sid, () => ({ loadError: null }));
  sessionStorage.setItem("enterprise-chat.activeSid", sid);
  patchRt(sid, () => ({ unread: false }));
  if (isNarrowViewport()) setState({ sidebarOpen: false });
  closeStream();
  await refreshTree(sid);
  if (getState().activeSid !== sid || rt(sid).loadError) return;
  connectStream(sid);
  void refreshQueue(sid);
  bumpArtifacts();
}

/** Retry loading a session whose tree failed to load (error state "Retry" button). */
export async function retrySession(sid: string): Promise<void> {
  patchRt(sid, () => ({ loadError: null, treeLoaded: false }));
  await selectSession(sid);
}

export async function refreshTree(sid: string): Promise<Tree | null> {
  const gen = bootGen;
  try {
    const tree = await api.nodes(sid);
    if (gen !== bootGen) return null;
    applyTree(sid, tree);
    return tree;
  } catch (e) {
    if (gen !== bootGen) return null; // a previous identity's request: stay silent
    if (e instanceof ApiError && e.status === 404) {
      toast("This conversation is no longer available", "error");
      setState((st) => ({ sessions: st.sessions.filter((s) => s.id !== sid) }));
      if (getState().activeSid === sid) newConversation();
    } else if (!rt(sid).treeLoaded) {
      // First load failed (network, 5xx, 401…): surface it instead of spinning forever.
      // Background refreshes of an already-loaded tree stay silent (transient).
      patchRt(sid, () => ({ loadError: errMsg(e) || "Something went wrong" }));
    }
    return null;
  }
}

function applyTree(sid: string, tree: Tree): void {
  const done = new Set(tree.completed_turn_ids);
  patchRt(sid, (prev) => {
    const live = Object.fromEntries(Object.entries(prev.live).filter(([id]) => !done.has(id)));
    let optimistic = prev.optimistic;
    if (
      optimistic &&
      (done.has(optimistic.turnId) ||
        tree.active_path.some((n) => n.node_type === "user" && n.payload.turn_id === optimistic!.turnId))
    )
      optimistic = null;
    return { tree, treeLoaded: true, loadError: null, live, optimistic };
  });
  upsertSession(tree.session);
}

// ============================================================================ SSE

let es: EventSource | null = null;
let esSid: string | null = null;
let retryTimer: ReturnType<typeof setTimeout> | null = null;
let refreshTimer: ReturnType<typeof setTimeout> | null = null;

function teardownStream(): void {
  flushDeltas();
  if (retryTimer) clearTimeout(retryTimer);
  if (refreshTimer) clearTimeout(refreshTimer);
  retryTimer = null;
  refreshTimer = null;
  es?.close();
  es = null;
  esSid = null;
}

export function closeStream(): void {
  teardownStream();
  setState({ conn: "offline", resumedFrom: null });
}

/** Manual "Reconnect" (after repeated failures): reset the backoff and resync history. */
export function reconnectNow(): void {
  const sid = getState().activeSid;
  if (!sid) return;
  setState({ connAttempts: 0 });
  connectStream(sid);
  void refreshTree(sid);
}

/** Transition to the sign-in gate on 401: close the stream, clear user state (stopping polling), and show authError. */
export function handleUnauthorized(err: unknown): boolean {
  if (!(err instanceof ApiError) || err.status !== 401) return false;
  closeStream();
  resetIdentityState();
  setState({ authError: "Your session has expired. Sign in again to continue." });
  return true;
}

/** After repeated failures, check whether the token expired (401) → sign-in screen. */
async function probeAuth(): Promise<void> {
  const gen = bootGen;
  try {
    await api.me();
  } catch (e) {
    if (gen !== bootGen) return;
    handleUnauthorized(e);
  }
}

export function connectStream(sid: string): void {
  teardownStream();
  const from = rt(sid).lastEventId;
  const source = new EventSource(streamUrl(sid, from));
  es = source;
  esSid = sid;
  setState({ conn: getState().connAttempts > 0 ? "reconnecting" : "connecting", resumedFrom: from });
  source.onopen = () => {
    if (esSid === sid) setState({ conn: "live", connAttempts: 0 });
  };
  source.onerror = () => {
    if (esSid !== sid) return;
    const attempts = getState().connAttempts + 1;
    const closed = source.readyState === EventSource.CLOSED;
    setState({ connAttempts: attempts, conn: closed && attempts >= DISCONNECTED_AFTER ? "offline" : "reconnecting" });
    if (attempts === DISCONNECTED_AFTER) void probeAuth();
    // While CONNECTING the browser retries on its own (sending Last-Event-ID). Once the
    // server closed the stream (401/403/5xx) we reopen it ourselves with backoff up to
    // DISCONNECTED_AFTER, then stop and rely on the manual Reconnect button.
    if (closed && attempts < DISCONNECTED_AFTER) {
      if (retryTimer) clearTimeout(retryTimer);
      retryTimer = setTimeout(() => {
        retryTimer = null;
        if (esSid === sid) connectStream(sid);
      }, backoffDelay(attempts));
    } else if (retryTimer) {
      clearTimeout(retryTimer);
      retryTimer = null;
    }
  };
  source.onmessage = (msg) => {
    if (esSid !== sid) return;
    try {
      handleEvent(sid, JSON.parse(msg.data) as StreamEvent);
    } catch (err) {
      console.error("bad SSE frame", err);
    }
  };
}

const newLive = (turnId: string): LiveTurn => ({
  turnId,
  thinking: "",
  text: "",
  tools: [],
  notices: [],
  citations: [],
  hitl: null,
  done: false,
  outcome: null,
  error: null,
});

function scheduleRefresh(sid: string): void {
  if (refreshTimer) clearTimeout(refreshTimer);
  const gen = bootGen;
  refreshTimer = setTimeout(() => {
    refreshTimer = null;
    if (gen !== bootGen) return;
    if (getState().activeSid !== sid && esSid !== sid) return;
    void refreshTree(sid);
    void loadSessions().catch(() => undefined);
    void refreshQueue(sid);
    bumpArtifacts();
  }, 150);
}

const ts = (ev: StreamEvent): number => (ev.created_at ? new Date(ev.created_at).getTime() : Date.now());

function nextMetaIfChanged(
  prevMeta: Record<string, TurnMeta>,
  turnId: string,
  at: number,
  model?: string,
  usage?: Usage,
  endedAt?: number,
): Record<string, TurnMeta> | undefined {
  const old = prevMeta[turnId];
  const nextStartedAt = Math.min(old?.startedAt ?? at, at);
  const nextModel = model ?? old?.model;
  const nextUsage = usage ?? old?.usage;
  const nextEndedAt = endedAt ?? old?.endedAt;
  if (
    old &&
    nextStartedAt === old.startedAt &&
    nextModel === old.model &&
    nextUsage === old.usage &&
    nextEndedAt === old.endedAt
  ) {
    return undefined;
  }
  return {
    ...prevMeta,
    [turnId]: { ...old, startedAt: nextStartedAt, model: nextModel, usage: nextUsage, endedAt: nextEndedAt },
  };
}

interface DeltaBucket {
  sid: string;
  turnId: string;
  text: string;
  thinking: string;
  lastEventId: string | null;
  earliestAt: number;
  model?: string;
  usage?: Usage;
}

let deltaBuf = new Map<string, DeltaBucket>();
let deltaRaf: number | null = null;

function applyDeltaBucket(b: DeltaBucket): void {
  patchRt(b.sid, (prev) => {
    const next: Partial<typeof prev> = {};
    if (b.lastEventId) next.lastEventId = b.lastEventId;

    const updatedMeta = nextMetaIfChanged(prev.meta, b.turnId, b.earliestAt, b.model, b.usage);
    if (updatedMeta) next.meta = updatedMeta;

    const completed = new Set(prev.tree?.completed_turn_ids ?? []);
    if (completed.has(b.turnId)) return next;

    let lt: LiveTurn = prev.live[b.turnId] ? { ...prev.live[b.turnId] } : newLive(b.turnId);
    if (lt.done && lt.outcome === "waiting_hitl") {
      lt = { ...newLive(b.turnId), notices: lt.notices, resumed: true };
    }
    if (b.thinking) lt.thinking += b.thinking;
    if (b.text) lt.text += b.text;
    next.live = { ...prev.live, [b.turnId]: lt };
    if (getState().activeSid !== b.sid) next.unread = true;
    return next;
  });

  const s = getState().sessions.find((x) => x.id === b.sid);
  if (s && !s.is_running && !rt(b.sid).tree?.completed_turn_ids.includes(b.turnId)) {
    upsertSession({ ...s, is_running: true, status: "running" });
  }
}

/** Flush any buffered SSE text/thinking deltas into the store immediately. */
export function flushDeltas(): void {
  if (deltaRaf !== null && typeof cancelAnimationFrame === "function") {
    cancelAnimationFrame(deltaRaf);
  }
  deltaRaf = null;
  if (!deltaBuf.size) return;
  const batch = deltaBuf;
  deltaBuf = new Map();
  for (const b of batch.values()) {
    applyDeltaBucket(b);
  }
}

export function handleEvent(sid: string, ev: StreamEvent): void {
  const p = ev.payload ?? {};
  const turnId = ev.turn_id;
  const at = ts(ev);

  if (ev.event_type === "text_delta" || ev.event_type === "thinking") {
    const key = `${sid}\0${turnId}`;
    const delta = String(p.delta ?? "");
    const existing = deltaBuf.get(key);
    if (existing) {
      if (ev.event_type === "text_delta") existing.text += delta;
      else existing.thinking += delta;
      if (ev.event_id) existing.lastEventId = ev.event_id;
      existing.earliestAt = Math.min(existing.earliestAt, at);
      if (typeof p.model === "string") existing.model = p.model;
      if (p.usage && typeof p.usage === "object") existing.usage = p.usage as Usage;
    } else {
      deltaBuf.set(key, {
        sid,
        turnId,
        text: ev.event_type === "text_delta" ? delta : "",
        thinking: ev.event_type === "thinking" ? delta : "",
        lastEventId: ev.event_id ?? null,
        earliestAt: at,
        model: typeof p.model === "string" ? p.model : undefined,
        usage: p.usage && typeof p.usage === "object" ? (p.usage as Usage) : undefined,
      });
    }
    if (typeof requestAnimationFrame === "function") {
      if (deltaRaf === null) {
        deltaRaf = requestAnimationFrame(() => {
          deltaRaf = null;
          flushDeltas();
        });
      }
    } else {
      flushDeltas();
    }
    return;
  }

  // Non-delta event: flush any pending deltas synchronously first to preserve ordering.
  flushDeltas();

  let refresh = false;
  let queueRefresh = false;

  patchRt(sid, (prev) => {
    const next: Partial<typeof prev> = {};
    if (ev.event_id) next.lastEventId = ev.event_id;

    // Telemetry kept for every turn (history included): timings, model, usage, A2A thinking.
    const updatedMeta = nextMetaIfChanged(
      prev.meta,
      turnId,
      at,
      typeof p.model === "string" ? p.model : undefined,
      p.usage && typeof p.usage === "object" ? (p.usage as Usage) : undefined,
      ev.event_type === "done" || ev.event_type === "error" ? at : undefined,
    );
    if (updatedMeta) next.meta = updatedMeta;

    if (ev.event_type === "tool_status" && typeof p.tool_call_id === "string") {
      // `awaiting_approval` is NOT terminal: the clock only stops on a terminal status.
      const t = nextToolTiming(prev.toolTimes[p.tool_call_id], String(p.status ?? ""), at);
      next.toolTimes = { ...prev.toolTimes, [p.tool_call_id]: t };
    }
    if (ev.event_type === "domain_thinking") {
      const list = prev.domain[turnId] ?? [];
      next.domain = {
        ...prev.domain,
        [turnId]: [...list, { agent: String(p.agent ?? "domain-agent"), text: String(p.text ?? ""), requestId: ev.request_id }],
      };
    }

    const completed = new Set(prev.tree?.completed_turn_ids ?? []);
    if (completed.has(turnId)) return next; // history already persisted

    let lt: LiveTurn = prev.live[turnId] ? { ...prev.live[turnId] } : newLive(turnId);
    // A HITL-suspended turn resumes with the same turn id.
    // Reset the content: the pre-HITL part is persisted history and renders above the
    // HITL bubble; the live view carries only the post-approval output (A6).
    if (lt.done && lt.outcome === "waiting_hitl" && ev.event_type !== "done" && ev.event_type !== "error") {
      lt = { ...newLive(turnId), notices: lt.notices, resumed: true };
    }
    switch (ev.event_type) {
      case "tool_status": {
        const status = String(p.status ?? "");
        if (typeof p.tool_call_id === "string") {
          const tools = lt.tools.slice();
          const i = tools.findIndex((t) => t.id === p.tool_call_id);
          const entry = { id: p.tool_call_id, name: String(p.tool_name ?? "tool"), status: toToolStatus(status) };
          if (i >= 0) tools[i] = entry;
          else tools.push(entry);
          lt.tools = tools;
          if (isTerminalToolStatus(status)) queueRefresh = true;
        } else if (status === "interrupted") {
          const steer = p.signal === "force_steer";
          lt.notices = [
            ...lt.notices,
            steer
              ? { kind: "steer", text: "Force steer — in-flight step interrupted, injecting your message" }
              : { kind: "cancel", text: "Stop signal received" },
          ];
          lt.text = "";
          lt.tools = lt.tools.map((t) =>
            t.status === "started" || t.status === "awaiting_approval" ? { ...t, status: "interrupted" } : t,
          );
          queueRefresh = true;
        } else if (status === "waiting_attachment") {
          lt.notices = [
            ...lt.notices,
            { kind: "attachment", text: `Waiting for document parsing: ${String(p.virtual_path ?? "attachment")}` },
          ];
        }
        break;
      }
      case "citation":
        lt.citations = normalizeCitations(p.citations);
        break;
      case "hitl_prompt":
        lt.hitl = p as unknown as HitlPrompt;
        // Suspended again: the segment streamed since the last resume gets persisted
        // as history and is superseded by this live view until the next resume.
        lt.resumed = false;
        refresh = true;
        break;
      case "done":
        lt.done = true;
        lt.outcome = typeof p.outcome === "string" ? p.outcome : "completed";
        if (lt.outcome === "blocked") lt.error = String(p.reason ?? "Blocked by policy");
        // A Plan Mode turn cancelled while waiting: the held-back calls never ran.
        if (lt.outcome === "cancelled")
          lt.tools = lt.tools.map((t) => (t.status === "awaiting_approval" ? { ...t, status: "cancelled" } : t));
        refresh = true;
        break;
      case "error":
        lt.done = true;
        lt.outcome = "failed";
        lt.error = String(p.message ?? p.error ?? "Unknown error");
        refresh = true;
        break;
      default:
        break;
    }
    next.live = { ...prev.live, [turnId]: lt };
    if (getState().activeSid !== sid) next.unread = true;
    return next;
  });

  if (queueRefresh) void refreshQueue(sid);
  if (refresh) scheduleRefresh(sid);
}

// ============================================================================ turns

function takeAttachmentIds(sid: string): string[] | null {
  const atts = rt(sid).attachments;
  if (atts.some((a) => a.status === "uploading")) {
    toast("Please wait for uploads to finish", "info");
    return null;
  }
  return atts.filter((a) => a.id && a.status !== "failed").map((a) => a.id!);
}

function markRunning(sid: string): void {
  const s = getState().sessions.find((x) => x.id === sid);
  if (s) upsertSession({ ...s, is_running: true, status: "running", updated_at: new Date().toISOString() });
}

/** Send from the composer: new turn when idle, pending queue when the agent is busy. */
export async function send(content: string, opts: { mode?: InjectionMode } = {}): Promise<boolean> {
  content = content.trim();
  if (!content) return false;
  const gen = bootGen;
  let sid = getState().activeSid;
  let created = false;
  try {
    if (!sid) {
      sid = await createSession(titleFromPrompt(content), content);
      if (gen !== bootGen) return false;
      created = true;
      setState({ activeSid: sid });
      sessionStorage.setItem("enterprise-chat.activeSid", sid);
      connectStream(sid);
    }
    const attachment_ids = takeAttachmentIds(sid);
    if (attachment_ids === null) return false;
    const session = getState().sessions.find((s) => s.id === sid);
    const idle = session && !isBusy(session) && session.status === "idle";
    if (!idle || opts.mode) {
      const mode = opts.mode ?? getState().queueMode;
      const res = await api.enqueue(sid, content, mode, attachment_ids);
      if (gen !== bootGen) return false;
      if (res.dispatched_turn_id) {
        patchRt(sid, (prev) => ({
          optimistic: { content, turnId: res.dispatched_turn_id! },
          live: { ...prev.live, [res.dispatched_turn_id!]: newLive(res.dispatched_turn_id!) },
        }));
        markRunning(sid);
      } else {
        toast(mode === "force_steer" ? "Steering the agent now" : "Added to the pending queue", "success");
      }
    } else {
      const res = await api.sendMessage(sid, content, attachment_ids, currentClientOptions());
      if (gen !== bootGen) return false;
      patchRt(sid, (prev) => ({
        optimistic: { content, turnId: res.turn_id },
        live: { ...prev.live, [res.turn_id]: newLive(res.turn_id) },
      }));
      markRunning(sid);
    }
    patchRt(sid, () => ({ attachments: [], draft: "" }));
    if (!es || esSid !== sid) connectStream(sid);
    void refreshQueue(sid);
    return true;
  } catch (e) {
    if (gen !== bootGen) return false;
    toast(errMsg(e), "error");
    // Belt & braces: the brand-new session must keep the prompt the user typed.
    if (created && sid) {
      const keep = sid;
      patchRt(keep, (prev) => ({ draft: prev.draft || content }));
    }
    return false;
  }
}

export async function cancelTurn(sid: string): Promise<void> {
  const session = getState().sessions.find((s) => s.id === sid);
  // A turn parked on a HITL prompt (ask_user / Plan Mode approval) is not "running":
  // cancel it explicitly so it ends as cancelled instead of waiting forever.
  if (session?.status === "waiting_hitl" && session.active_turn_id) {
    const turnId = session.active_turn_id;
    try {
      const res = await api.cancel(sid);
      if (res.signalled) {
        clearHitl(sid, turnId);
        scheduleRefresh(sid);
        toast("Cancelling…", "info");
        return;
      }
    } catch {
      /* fall through to the explicit HITL cancel decision */
    }
    await cancelHitl(sid, turnId);
    return;
  }
  try {
    const res = await api.cancel(sid);
    toast(res.signalled ? "Stopping the agent…" : "Nothing is running", "info");
  } catch (e) {
    toast(errMsg(e), "error");
  }
}

async function waitIdle(sid: string, ms = 8000): Promise<boolean> {
  const gen = bootGen;
  const end = Date.now() + ms;
  while (Date.now() < end) {
    const s = await api.getSession(sid);
    if (gen !== bootGen) return false;
    if (!s.is_running && s.status !== "running" && s.status !== "waiting_hitl") return true;
    await new Promise((r) => setTimeout(r, 250));
    if (gen !== bootGen) return false;
  }
  return false;
}

export async function submitEdit(sid: string, nodeId: string, content: string): Promise<boolean> {
  content = content.trim();
  if (!content) return false;
  const gen = bootGen;
  try {
    const session = getState().sessions.find((s) => s.id === sid);
    if (session?.status === "waiting_hitl" && session.active_turn_id) {
      // Never fork while a turn is parked on the user: end it first.
      await cancelHitl(sid, session.active_turn_id);
      if (gen !== bootGen) return false;
      await waitIdle(sid);
      if (gen !== bootGen) return false;
    } else if (isBusy(session)) {
      await api.cancel(sid);
      if (gen !== bootGen) return false;
      await waitIdle(sid);
      if (gen !== bootGen) return false;
    }
    const res = await api.edit(sid, nodeId, content, [], currentClientOptions());
    if (gen !== bootGen) return false;
    patchRt(sid, (prev) => ({
      editing: null,
      optimistic: { content, turnId: res.turn_id },
      live: { ...prev.live, [res.turn_id]: newLive(res.turn_id) },
    }));
    markRunning(sid);
    toast("Created a new branch from your edit", "success");
    await refreshTree(sid);
    return gen === bootGen;
  } catch (e) {
    if (gen !== bootGen) return false;
    toast(errMsg(e), "error");
    return false;
  }
}

export async function switchBranch(sid: string, branchId: string): Promise<boolean> {
  try {
    const tree = await api.switchBranch(sid, branchId);
    applyTree(sid, tree);
    bumpArtifacts();
    return true;
  } catch (e) {
    toast(errMsg(e), "error");
    return false;
  }
}

export const HITL_CANCEL_MESSAGE = "Cancelled by user";
export const HITL_REJECT_MESSAGE = "Rejected by user";

/** Locally clear the prompt so the card disappears while the turn resumes / winds down. */
function clearHitl(sid: string, turnId: string): void {
  patchRt(sid, (prev) => {
    const lt = prev.live[turnId];
    // Resume: only post-HITL output streams into the live view from here on (A6).
    return lt ? { live: { ...prev.live, [turnId]: { ...newLive(turnId), notices: lt.notices, resumed: true } } } : {};
  });
}

/**
 * Resume a HITL-suspended turn.
 *  * `approve` (default): `answer` is the reply / optional approval note;
 *  * `reject`: `answer` is optional feedback — the agent keeps going and changes course;
 *  * `cancel`: the turn ends as cancelled.
 */
export async function answerHitl(sid: string, turnId: string, answer: string, decision?: HitlDecision): Promise<boolean> {
  answer = answer.trim();
  if (decision === "reject") answer ||= HITL_REJECT_MESSAGE;
  else if (decision === "cancel") answer ||= HITL_CANCEL_MESSAGE;
  if (!answer) return false;
  try {
    await api.submitHitl(sid, turnId, answer, decision);
    clearHitl(sid, turnId);
    markRunning(sid);
    scheduleRefresh(sid);
    return true;
  } catch (e) {
    toast(errMsg(e), "error");
    return false;
  }
}

/** Cancel a turn waiting on the user (HITL card "Cancel" / composer Stop). */
export async function cancelHitl(sid: string, turnId: string): Promise<void> {
  try {
    await api.submitHitl(sid, turnId, HITL_CANCEL_MESSAGE, "cancel");
    clearHitl(sid, turnId);
    markRunning(sid);
    scheduleRefresh(sid);
    toast("Cancelling…", "info");
    return;
  } catch {
    /* already resumed elsewhere, or an older server: fall back to the session cancel */
  }
  try {
    const res = await api.cancel(sid);
    if (res.signalled) clearHitl(sid, turnId);
    toast(res.signalled ? "Cancelling…" : "Nothing is running", "info");
  } catch (e) {
    toast(errMsg(e), "error");
  }
  scheduleRefresh(sid);
}

// ============================================================================ pending queue

export async function refreshQueue(sid: string): Promise<void> {
  const gen = bootGen;
  try {
    const { items } = await api.queue(sid);
    if (gen !== bootGen) return;
    patchRt(sid, () => ({ queue: items }));
  } catch {
    /* session switched or removed */
  }
}

export async function patchQueueItem(
  sid: string,
  qid: string,
  body: { content?: string; injection_mode?: InjectionMode },
): Promise<void> {
  try {
    await api.patchQueue(sid, qid, body);
  } catch (e) {
    toast(e instanceof ApiError && e.status === 409 ? "Too late — the agent already picked this up" : errMsg(e), "error");
  }
  await refreshQueue(sid);
}

export async function steerQueueItem(sid: string, qid: string): Promise<void> {
  try {
    await api.steer(sid, qid);
    toast("Steering the agent with this message", "success");
  } catch (e) {
    toast(errMsg(e), "error");
  }
  await refreshQueue(sid);
}

export async function deleteQueueItem(sid: string, qid: string): Promise<void> {
  patchRt(sid, (prev) => ({ queue: prev.queue.filter((q) => q.id !== qid) }));
  try {
    await api.deleteQueue(sid, qid);
  } catch (e) {
    toast(errMsg(e), "error");
  }
  await refreshQueue(sid);
}

// ============================================================================ uploads & artifacts

export function bumpArtifacts(): void {
  setState((s) => ({ artifactsVersion: s.artifactsVersion + 1 }));
}

let localSeq = 0;
function patchAttachment(sid: string, localId: string, patch: Partial<Attachment>): void {
  patchRt(sid, (prev) => ({ attachments: prev.attachments.map((a) => (a.localId === localId ? { ...a, ...patch } : a)) }));
}

export function removeAttachment(sid: string, localId: string): void {
  patchRt(sid, (prev) => ({ attachments: prev.attachments.filter((a) => a.localId !== localId) }));
}

export async function uploadFiles(files: File[]): Promise<void> {
  if (!files.length) return;
  const gen = bootGen;
  let sid = getState().activeSid;
  const maxBytes = getState().me?.limits.max_upload_bytes ?? Infinity;
  try {
    if (!sid) {
      sid = await createSession(titleFromPrompt(`Analyze ${files[0].name}`));
      if (gen !== bootGen) return;
      setState({ activeSid: sid });
      sessionStorage.setItem("enterprise-chat.activeSid", sid);
      connectStream(sid);
    }
  } catch (e) {
    if (gen !== bootGen) return;
    toast(errMsg(e), "error");
    return;
  }
  await Promise.all(
    files.map(async (file) => {
      if (gen !== bootGen) return;
      const localId = `u${++localSeq}`;
      const lane = uploadLane({ filename: file.name, content_type: file.type });
      const entry: Attachment = {
        localId,
        name: file.name,
        size: file.size,
        route: lane === "document" ? "docling" : "direct",
        contentType: file.type || undefined,
        meta: { lane },
        status: "uploading",
      };
      patchRt(sid!, (prev) => ({ attachments: [...prev.attachments, entry] }));
      if (file.size > maxBytes) {
        patchAttachment(sid!, localId, { status: "failed", error: "File is too large" });
        toast(`${file.name} exceeds the upload limit`, "error");
        return;
      }
      try {
        const res = await api.upload(sid!, file);
        if (gen !== bootGen) return;
        patchAttachment(sid!, localId, {
          id: res.artifact_id,
          status: res.status,
          route: res.route,
          virtualPath: res.virtual_path,
          contentType: res.content_type || file.type || undefined,
          pages: res.pages,
          meta: {
            lane: res.lane ?? uploadLane({ filename: file.name, content_type: res.content_type || file.type }),
            summary: res.summary,
            pages: res.pages,
            scanned_pages: res.scanned_pages,
            profile_path: res.profile_path,
            index_path: res.index_path,
            display_artifact_id: res.display_artifact_id,
            orig_width: res.orig_width,
            orig_height: res.orig_height,
            disp_width: res.disp_width,
            disp_height: res.disp_height,
          },
        });
        bumpArtifacts();
        if (res.status === "processing") void pollIngestion(sid!, localId, res.artifact_id);
      } catch (e) {
        if (gen !== bootGen) return;
        const status = e instanceof ApiError ? e.status : undefined;
        patchAttachment(sid!, localId, { status: "failed", error: errMsg(e), errorStatus: status });
        // 4xx = the server rejected the file itself (password-protected PDF, corrupt image, …).
        toast(
          status !== undefined && status >= 400 && status < 500
            ? `${file.name} was rejected: ${errMsg(e)}`
            : `Upload failed: ${errMsg(e)}`,
          "error",
        );
      }
    }),
  );
  if (gen !== bootGen) return;
  void refreshTree(sid);
}

async function pollIngestion(sid: string, localId: string, aid: string): Promise<void> {
  const gen = bootGen;
  for (let i = 0; i < 180; i++) {
    await new Promise((r) => setTimeout(r, 1000));
    if (gen !== bootGen) return;
    try {
      const st = await api.uploadStatus(sid, aid);
      if (gen !== bootGen) return;
      const counted = st.outputs.filter((o) => o.virtual_path.includes("/pages/")).length;
      const known = rt(sid).attachments.find((a) => a.localId === localId)?.pages;
      const pages = counted || known || 0;
      patchAttachment(sid, localId, { status: st.status, pages: pages || undefined });
      if (st.status !== "processing" && st.status !== "uploading") {
        if (st.status === "ready") toast(`Parsed ${st.artifact.filename}${pages ? ` · ${pages} pages` : ""}`, "success");
        bumpArtifacts();
        return;
      }
    } catch {
      return;
    }
  }
}

// ============================================================================ turn options

/** Domain agents the signed-in identity is granted by AAA (GET /me). */
export function grantedAgents() {
  return getState().me?.capabilities.domain_agents ?? [];
}

export function currentClientOptions() {
  return toClientOptions(getState().turnOptions, grantedAgents());
}

export function updateTurnOptions(patch: Partial<TurnOptions> | ((prev: TurnOptions) => Partial<TurnOptions>)): void {
  const prev = getState().turnOptions;
  const next = { ...prev, ...(typeof patch === "function" ? patch(prev) : patch) };
  setState({ turnOptions: next });
  saveTurnOptions(getState().me?.user_id, next);
}

export function toggleTkmsSpace(id: string): void {
  updateTurnOptions((p) => ({
    tkmsSpaces: p.tkmsSpaces.includes(id) ? p.tkmsSpaces.filter((x) => x !== id) : [...p.tkmsSpaces, id],
  }));
}

export function toggleDomainAgent(name: string): void {
  updateTurnOptions((p) => ({
    disabledAgents: p.disabledAgents.includes(name) ? p.disabledAgents.filter((x) => x !== name) : [...p.disabledAgents, name],
  }));
}

// ============================================================================ chrome

export function toggleTheme(): void {
  const next = getState().theme === "dark" ? "light" : "dark";
  document.documentElement.classList.toggle("dark", next === "dark");
  try {
    localStorage.setItem("enterprise-chat.theme", next);
  } catch {
    /* ignore */
  }
  setState({ theme: next });
}

export function toggleSidebar(): void {
  const open = !getState().sidebarOpen;
  // The narrow overlay drawer's open/closed state must not become the desktop preference.
  if (!isNarrowViewport()) {
    try {
      localStorage.setItem("enterprise-chat.sidebar", open ? "1" : "0");
    } catch {
      /* ignore */
    }
  }
  setState({ sidebarOpen: open });
}
