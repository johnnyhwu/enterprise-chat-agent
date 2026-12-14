import { cloneElement, memo, useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import clsx from "clsx";
import { ChevronLeft, ChevronRight, Check, Copy, CornerDownRight, FileUp, Hand, Loader2, Pencil } from "lucide-react";
import type { PathNode, Session } from "@/api/types";
import { useCopy } from "@/lib/hooks";
import { lockState, queueModeLabel, scrollBehavior, type LockState } from "@/lib/interaction";
import { isPlainEscape, isSubmitEnter } from "@/lib/keys";
import {
  canEditUserNode,
  extractImageRefs,
  groupPath,
  historyTurnView,
  hitlResponseSummary,
  liveTurnView,
  persistedToolIds,
  supersededSegments,
  type Block,
  type TurnView,
  type TurnViewRt,
} from "@/lib/turns";
import { patchRt, useStore, type DomainEntry, type LiveTurn, type SessionRt, type ToolTiming, type TurnMeta } from "@/store/store";
import { submitEdit, switchBranch } from "@/store/actions";
import { ImageRefGrid } from "./LazyAuthImage";
import { Markdown } from "./Markdown";
import {
  ActivityDisclosure,
  CancelledBanner,
  Citations,
  ErrorBanner,
  GuardrailBanner,
  HitlCard,
  TurnFooter,
} from "./TurnParts";

// ------------------------------------------------------------------ shared user bubble (B6 + R7)

export function UserBubble({ children, className }: { children: ReactNode; className?: string }) {
  return (
    <div
      className={clsx(
        "min-w-0 max-w-[85%] whitespace-pre-wrap break-words [overflow-wrap:anywhere] rounded-[20px] px-4 py-2.5 text-md leading-[1.6] text-fg",
        className,
      )}
    >
      {children}
    </div>
  );
}

// ------------------------------------------------------------------ assistant turn (R2 + R5 + B9 + B10f/h)

export const AssistantTurn = memo(function AssistantTurn({
  sid,
  view,
  isLatest = false,
  appear = false,
}: {
  sid: string;
  view: TurnView;
  isLatest?: boolean;
  appear?: boolean;
}) {
  const [flash, setFlash] = useState<number | null>(null);
  const flashTimer = useRef<number | null>(null);

  useEffect(
    () => () => {
      if (flashTimer.current !== null) window.clearTimeout(flashTimer.current);
    },
    [],
  );

  const onCite = useCallback(
    (n: number) => {
      if (flashTimer.current !== null) window.clearTimeout(flashTimer.current);
      setFlash(null);
      requestAnimationFrame(() => {
        setFlash(n);
        requestAnimationFrame(() => {
          document.getElementById(`cite-${view.turnId}-${n}`)?.scrollIntoView({ behavior: scrollBehavior(), block: "nearest" });
        });
      });
      flashTimer.current = window.setTimeout(() => {
        setFlash(null);
        flashTimer.current = null;
      }, 1400);
    },
    [view.turnId],
  );

  const empty = view.running && !view.text && !view.thinking && !view.tools.length && !view.domain.length && !view.notices.length;
  const finished = !view.running && !view.hitl;
  const showFooter = finished && !view.blockedReason && Boolean(view.text || view.cancelled || view.error);

  return (
    <div className={clsx("group/turn mt-4 first:mt-0 min-w-0", appear && "animate-fadeIn")} data-turn-id={view.turnId}>
      <ActivityDisclosure
        thinking={view.thinking}
        tools={view.tools}
        domain={view.domain}
        notices={view.notices}
        running={view.running}
        paused={!!view.hitl}
        elapsedMs={view.elapsedMs}
      />
      {empty && (
        <div className="flex items-center gap-2 py-1 text-ui">
          <span className="h-1.5 w-1.5 rounded-full bg-accent animate-pulseDot motion-reduce:animate-none" />
          <span className="shimmer-text">Thinking…</span>
        </div>
      )}
      {view.blockedReason ? (
        <GuardrailBanner reason={view.blockedReason} />
      ) : view.error ? (
        <ErrorBanner message={view.error} />
      ) : view.cancelled ? (
        <CancelledBanner />
      ) : (
        (view.text || (view.running && !empty && !view.hitl)) && (
          <Markdown
            text={view.text}
            streaming={view.running && !view.hitl}
            citations={view.citations}
            onCite={onCite}
          />
        )
      )}
      {!view.cancelled && <Citations citations={view.citations} turnId={view.turnId} flash={flash} />}
      {view.hitl && <HitlCard sid={sid} turnId={view.turnId} prompt={view.hitl} />}
      {!view.blockedReason && (
        <TurnFooter
          text={view.text}
          model={view.model}
          usage={view.usage}
          elapsedMs={view.elapsedMs}
          visible={showFooter}
          isLatest={isLatest}
        />
      )}
    </div>
  );
});

// ------------------------------------------------------------------ user message

const UserMessage = memo(function UserMessage({ sid, node, editing, lock }: { sid: string; node: PathNode; editing: boolean; lock: LockState }) {
  const p = node.payload;
  const [copied, copy] = useCopy();
  const [draft, setDraft] = useState(p.text ?? "");
  const [saving, setSaving] = useState(false);
  const [switching, setSwitching] = useState(false);
  // Refs make the guards synchronous: two clicks in the same tick both see `saving=false`.
  const savingRef = useRef(false);
  const stoppingRef = useRef(false);
  const switchingRef = useRef(false);
  const taRef = useRef<HTMLTextAreaElement>(null);
  useEffect(() => {
    if (editing && taRef.current) {
      const ta = taRef.current;
      ta.focus();
      ta.setSelectionRange(ta.value.length, ta.value.length);
      ta.style.height = `${Math.min(320, ta.scrollHeight)}px`;
    }
  }, [editing]);

  const sib = node.siblings ?? [];
  const i = node.sibling_index ?? 0;
  const images = extractImageRefs(p);
  const imageIds = new Set(images.map((r) => r.artifact_id));
  // Image attachments are shown as thumbnails; only count the remaining ones.
  const otherAttachments = (p.attachment_ids ?? []).filter((id) => !imageIds.has(id)).length;
  const canEdit = canEditUserNode(node);

  const go = async (bid?: string | null) => {
    if (!bid || switchingRef.current || lock.locked) return;
    switchingRef.current = true;
    setSwitching(true);
    try {
      await switchBranch(sid, bid);
    } finally {
      switchingRef.current = false;
      setSwitching(false);
    }
  };

  if (editing) {
    const save = async () => {
      if (savingRef.current || !draft.trim()) return;
      savingRef.current = true;
      stoppingRef.current = lock.locked;
      setSaving(true);
      try {
        await submitEdit(sid, node.id, draft);
      } finally {
        savingRef.current = false;
        setSaving(false);
      }
    };
    const cancelEdit = () => {
      if (!savingRef.current) patchRt(sid, () => ({ editing: null }));
    };
    return (
      <div className="ml-auto mt-10 first:mt-0 w-full max-w-[85%] animate-fadeIn">
        <div className="rounded-2xl border border-accent/40 bg-elev p-3 shadow-card">
          <textarea
            ref={taRef}
            value={draft}
            readOnly={saving}
            aria-label="Edit message"
            onChange={(e) => {
              setDraft(e.target.value);
              e.target.style.height = "auto";
              e.target.style.height = `${Math.min(320, e.target.scrollHeight)}px`;
            }}
            onKeyDown={(e) => {
              if (isSubmitEnter(e)) {
                e.preventDefault();
                void save();
              } else if (isPlainEscape(e)) {
                e.preventDefault();
                e.stopPropagation();
                cancelEdit();
              }
            }}
            className="w-full resize-none bg-transparent text-base leading-[1.6] text-fg outline-none sm:text-md"
            rows={1}
          />
          <div className="mt-2 flex items-center justify-between gap-2">
            <span className="text-xs text-subtle">
              {lock.waiting
                ? "Saving will cancel the pending request and create a new branch"
                : lock.busy
                  ? "Saving will stop the running response and create a new branch"
                  : "Saving creates a new branch"}
            </span>
            <div className="flex gap-2">
              <button type="button" className="btn btn-ghost" disabled={saving} onClick={cancelEdit}>
                Cancel
              </button>
              <button
                type="button"
                className="btn btn-primary"
                data-testid="edit-save"
                disabled={!draft.trim() || saving}
                aria-busy={saving || undefined}
                onClick={() => void save()}
              >
                {saving ? (
                  <>
                    <Loader2 className="h-3.5 w-3.5 animate-spin" /> {stoppingRef.current ? "Stopping…" : "Submitting…"}
                  </>
                ) : (
                  "Save & submit"
                )}
              </button>
            </div>
          </div>
        </div>
      </div>
    );
  }

  const switchTitle = lock.reason ?? (switching ? "Switching version…" : "Switch between edited versions");
  return (
    <div className="group/user mt-10 first:mt-0 flex flex-col items-end">
      {p.injected && (
        <div className="mb-1 flex items-center gap-1 text-xs text-subtle">
          <CornerDownRight className="h-3 w-3" /> Injected from queue · {queueModeLabel(p.injection_mode)}
        </div>
      )}
      <ImageRefGrid refs={images} className="mb-1.5" />
      {p.text && (
        <UserBubble
          className={p.injected ? "border border-dashed border-warn/35 bg-warn/[0.06]" : "bg-hover"}
        >
          {p.text}
        </UserBubble>
      )}
      {otherAttachments > 0 && (
        <div className="mt-1 text-xs text-subtle">
          {images.length > 0 ? "+ " : ""}
          {otherAttachments} {images.length > 0 ? "other " : ""}attachment{otherAttachments === 1 ? "" : "s"}
        </div>
      )}
      <div className="mt-1 flex h-7 items-center gap-0.5 text-subtle">
        {sib.length > 1 && (
          <div
            role="group"
            aria-label={`Version ${i + 1} of ${sib.length}`}
            aria-busy={switching || undefined}
            data-testid="branch-switcher"
            className={clsx("mr-1 flex items-center text-xs tabular-nums", switching && "opacity-60")}
            title={switchTitle}
          >
            <button
              type="button"
              className="icon-btn h-6 w-6"
              disabled={i === 0 || lock.locked || switching}
              onClick={() => void go(sib[i - 1]?.branch_id)}
              aria-label="Previous version"
              title={lock.reason ?? "Previous version"}
            >
              <ChevronLeft className="h-3.5 w-3.5" />
            </button>
            <span aria-live="polite" className="inline-flex min-w-[2.5rem] items-center justify-center gap-1">
              {switching && <Loader2 className="h-3 w-3 animate-spin" aria-hidden />}
              {i + 1} / {sib.length}
            </span>
            <button
              type="button"
              className="icon-btn h-6 w-6"
              disabled={i === sib.length - 1 || lock.locked || switching}
              onClick={() => void go(sib[i + 1]?.branch_id)}
              aria-label="Next version"
              title={lock.reason ?? "Next version"}
            >
              <ChevronRight className="h-3.5 w-3.5" />
            </button>
          </div>
        )}
        <div className="flex items-center opacity-0 transition-opacity group-hover/user:opacity-100 focus-within:opacity-100 [@media(hover:none)]:opacity-100">
          <button type="button" className="icon-btn h-7 w-7" title={copied ? "Copied" : "Copy"} aria-label={copied ? "Copied" : "Copy message"} onClick={() => copy(p.text ?? "")}>
            {copied ? <Check className="h-3.5 w-3.5 text-emerald-500" /> : <Copy className="h-3.5 w-3.5" />}
            <span className="sr-only" role="status">{copied ? "Copied to clipboard" : ""}</span>
          </button>
          {canEdit && (
            <button
              type="button"
              className="icon-btn h-7 w-7"
              data-testid="edit-message"
              disabled={lock.locked}
              title={lock.reason ?? "Edit message"}
              aria-label="Edit message"
              onClick={() => {
                if (lock.locked) return;
                setDraft(p.text ?? "");
                patchRt(sid, () => ({ editing: node.id }));
              }}
            >
              <Pencil className="h-3.5 w-3.5" />
            </button>
          )}
        </div>
      </div>
    </div>
  );
});

// ------------------------------------------------------------------ list (B3 + R7)

const HitlResponseBubble = memo(function HitlResponseBubble({ node }: { node: PathNode }) {
  const r = hitlResponseSummary(node.payload);
  return (
    <div className="mt-4 first:mt-0 flex justify-end" data-testid="hitl-response">
      <div className="inline-flex max-w-[85%] items-center gap-2 rounded-2xl bg-accent/10 px-4 py-2 text-ui text-fg">
        <Hand className="h-3.5 w-3.5 shrink-0 text-accent" />
        {r.label && (
          <span
            className={clsx(
              "shrink-0 rounded-full px-2 text-xs font-semibold leading-5",
              r.decision === "approve" && "bg-success/[0.12] text-success",
              r.decision === "reject" && "bg-danger/[0.12] text-danger",
              r.decision === "cancel" && "bg-hover text-muted",
            )}
          >
            {r.label}
          </span>
        )}
        {r.tool && r.label && <span className="shrink-0 font-mono text-xs text-muted">· {r.tool}</span>}
        {(r.detail || !r.label) && (
          <span className="min-w-0 whitespace-pre-wrap break-words [overflow-wrap:anywhere]">{r.detail ?? r.text}</span>
        )}
      </div>
    </div>
  );
});

/** Stable React key for a turn block so live → history reconciles in place (B3). */
export function turnBlockKey(turnId: string, fallbackId: string, segIndex = 0, totalSegs = 1): string {
  if (!turnId) return fallbackId;
  if (totalSegs > 1 && segIndex < totalSegs - 1) return `turn-${turnId}-seg-${segIndex}`;
  return `turn-${turnId}`;
}

/**
 * Count how many rendered segments share a turnId (non-superseded history segments plus
 * trailing live turns) so a pre-HITL history segment gets `turn-${turnId}-seg-0` and the
 * trailing live resumed turn gets `turn-${turnId}` (zero duplicate keys, zero remount on done).
 */
export function computeTurnSegTotals(
  blocks: readonly Block[],
  superseded: ReadonlySet<Block>,
  liveTurns: readonly LiveTurn[],
): Map<string, number> {
  const totals = new Map<string, number>();
  for (const b of blocks) {
    if (b.kind === "turn" && b.turnId && !superseded.has(b)) {
      totals.set(b.turnId, (totals.get(b.turnId) ?? 0) + 1);
    }
  }
  for (const lt of liveTurns) {
    if (lt.turnId) {
      totals.set(lt.turnId, (totals.get(lt.turnId) ?? 0) + 1);
    }
  }
  return totals;
}

const EMPTY_PATH: PathNode[] = [];
const EMPTY_LIVE: Record<string, LiveTurn> = {};
const EMPTY_DOMAIN: Record<string, DomainEntry[]> = {};
const EMPTY_TOOL_TIMES: Record<string, ToolTiming> = {};
const EMPTY_META: Record<string, TurnMeta> = {};

interface MessageListRenderArgs {
  sid: string;
  session: Session | null;
  live: Record<string, LiveTurn>;
  rtSlice: TurnViewRt;
  editingId: string | null;
  optimistic: SessionRt["optimistic"];
  lock: LockState;
  blocks: Block[];
  historyViews: Map<Block, TurnView>;
}

function renderMessageList({
  sid,
  live,
  rtSlice,
  editingId,
  optimistic,
  lock,
  blocks,
  historyViews,
}: MessageListRenderArgs): JSX.Element {
  const liveTurns = Object.values(live);
  const superseded = supersededSegments(blocks, live);
  const turnSegTotals = computeTurnSegTotals(blocks, superseded, liveTurns);
  const turnSegSeen = new Map<string, number>();
  const usedUserKeys = new Set<string>();

  const items: JSX.Element[] = [];
  for (const b of blocks) {
    switch (b.kind) {
      case "user": {
        const tid = b.node.payload.turn_id;
        const candidate = tid ? `user-${tid}` : b.node.id;
        const key = usedUserKeys.has(candidate) ? b.node.id : candidate;
        usedUserKeys.add(key);
        items.push(<UserMessage key={key} sid={sid} node={b.node} editing={editingId === b.node.id} lock={lock} />);
        break;
      }
      case "upload":
        items.push(
          <div key={b.node.id} className="mt-6 first:mt-0 flex flex-col items-end gap-1.5">
            <ImageRefGrid refs={extractImageRefs(b.node.payload)} />
            <div className="inline-flex max-w-[85%] items-center gap-2 rounded-xl border border-line bg-panel px-3 py-1.5 text-sm text-muted">
              <FileUp className="h-3.5 w-3.5 shrink-0" />
              <span className="truncate">{(b.node.payload.text ?? "").replace(/^\[Uploaded file:\s*|\]$/g, "")}</span>
            </div>
          </div>,
        );
        break;
      case "blocked":
        items.push(
          <div key={b.node.id} className="mt-10 first:mt-0 flex flex-col gap-3">
            {b.node.payload.blocked_input && (
              <UserBubble className="ml-auto bg-hover text-fg/70 line-through decoration-danger/40">
                {b.node.payload.blocked_input}
              </UserBubble>
            )}
            <GuardrailBanner reason={b.node.payload.reason} />
          </div>,
        );
        break;
      case "hitl":
        items.push(<HitlResponseBubble key={b.node.id} node={b.node} />);
        break;
      case "compaction":
        items.push(
          <div key={b.node.id} className="mt-6 first:mt-0 flex items-center gap-3 text-xs text-subtle">
            <div className="h-px flex-1 bg-line" /> Earlier context summarized <div className="h-px flex-1 bg-line" />
          </div>,
        );
        break;
      case "turn": {
        if (superseded.has(b)) break;
        const idx = turnSegSeen.get(b.turnId) ?? 0;
        turnSegSeen.set(b.turnId, idx + 1);
        const total = turnSegTotals.get(b.turnId) ?? 1;
        const key = turnBlockKey(b.turnId, b.nodes[0].id, idx, total);
        items.push(<AssistantTurn key={key} sid={sid} view={historyViews.get(b)!} />);
        break;
      }
    }
  }
  if (optimistic) {
    const optKey = `user-${optimistic.turnId}`;
    items.push(
      <div key={usedUserKeys.has(optKey) ? "optimistic" : optKey} className="mt-10 first:mt-0 flex justify-end animate-fadeIn">
        <UserBubble className="bg-hover">{optimistic.content}</UserBubble>
      </div>,
    );
  }
  for (const lt of liveTurns) {
    items.push(
      <AssistantTurn
        key={`turn-${lt.turnId}`}
        sid={sid}
        view={liveTurnView(lt, rtSlice, persistedToolIds(blocks, lt.turnId, superseded))}
        appear={!lt.text}
      />,
    );
  }

  // Mark the final AssistantTurn so its footer actions remain visible (R9).
  for (let i = items.length - 1; i >= 0; i--) {
    if (items[i].type === AssistantTurn) {
      items[i] = cloneElement(items[i], { isLatest: true });
      break;
    }
  }

  return <div className="flex flex-col gap-0">{items}</div>;
}

/** Store-connected MessageList with narrow subscriptions and memoized history TurnViews. */
export function ConnectedMessageList({ sid, session }: { sid: string; session: Session | null }) {
  const path = useStore((s) => s.per[sid]?.tree?.active_path ?? EMPTY_PATH);
  const live = useStore((s) => s.per[sid]?.live ?? EMPTY_LIVE);
  const domain = useStore((s) => s.per[sid]?.domain ?? EMPTY_DOMAIN);
  const toolTimes = useStore((s) => s.per[sid]?.toolTimes ?? EMPTY_TOOL_TIMES);
  const meta = useStore((s) => s.per[sid]?.meta ?? EMPTY_META);
  const editingId = useStore((s) => s.per[sid]?.editing ?? null);
  const optimistic = useStore((s) => s.per[sid]?.optimistic ?? null);

  const lock = useMemo(() => lockState(session), [session?.status, session?.is_running]);
  const blocks = useMemo(() => groupPath(path), [path]);
  const rtSlice = useMemo(() => ({ domain, toolTimes, meta }), [domain, toolTimes, meta]);
  const historyViews = useMemo(() => {
    const map = new Map<Block, TurnView>();
    for (const b of blocks) {
      if (b.kind === "turn") map.set(b, historyTurnView(b, rtSlice, session));
    }
    return map;
  }, [blocks, rtSlice, session?.status, session?.active_turn_id]);

  return renderMessageList({ sid, session, live, rtSlice, editingId, optimistic, lock, blocks, historyViews });
}

/** Stateless MessageList for direct/SSR rendering and unit tests. */
export function MessageList({ sid, rtState, session }: { sid: string; rtState: SessionRt; session: Session | null }) {
  const path = rtState.tree?.active_path ?? EMPTY_PATH;
  const lock = lockState(session);
  const blocks = groupPath(path);
  const historyViews = new Map<Block, TurnView>();
  for (const b of blocks) {
    if (b.kind === "turn") historyViews.set(b, historyTurnView(b, rtState, session));
  }
  return renderMessageList({
    sid,
    session,
    live: rtState.live,
    rtSlice: rtState,
    editingId: rtState.editing,
    optimistic: rtState.optimistic,
    lock,
    blocks,
    historyViews,
  });
}
