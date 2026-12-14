import { memo, useCallback, useEffect, useMemo, useRef, useState } from "react";
import clsx from "clsx";
import {
  ArrowUp,
  Check,
  ChevronDown,
  CircleAlert,
  CornerDownRight,
  FileText,
  ListPlus,
  Loader2,
  Paperclip,
  Pencil,
  Repeat,
  Square,
  Trash2,
  X,
  Clock3,
  FileType2,
  Image as ImageIcon,
  Table2,
} from "lucide-react";
import type { PendingItem, Session, UploadLane } from "@/api/types";
import { bytes } from "@/lib/format";
import { ACCEPTED_UPLOADS, extractClipboardFiles, formatUploadBadge, UPLOAD_HINT } from "@/lib/uploads";
import { useClickOutside, useMenuKeyboard } from "@/lib/hooks";
import { isPlainEscape, isSubmitEnter, shortcutLabel } from "@/lib/keys";
import {
  composerControls,
  createEditGuard,
  QUEUE_MODE_HINT,
  QUEUE_MODE_LABEL,
  queueModeLabel,
  type EditGuard,
} from "@/lib/interaction";
import { pendingHitl } from "@/lib/turns";
import { getState, isBusy, patchRt, setState, useStore, type Attachment } from "@/store/store";
import {
  answerHitl,
  cancelTurn,
  deleteQueueItem,
  patchQueueItem,
  removeAttachment,
  send,
  steerQueueItem,
  uploadFiles,
} from "@/store/actions";
import { LazyAuthImage } from "./LazyAuthImage";
import { TurnOptionsBar } from "./TurnOptionsBar";

// ------------------------------------------------------------------ attachment chips

const LANE_ICON: Record<UploadLane, typeof FileText> = {
  text: FileText,
  tabular: Table2,
  image: ImageIcon,
  document: FileType2,
};

// Lane tints come from the shared status tokens only (no ad-hoc hues).
const LANE_TINT: Record<UploadLane, string> = {
  text: "bg-fg/[0.06] text-muted",
  tabular: "bg-success/10 text-success",
  image: "bg-accent/10 text-accent",
  document: "bg-info/10 text-info",
};

const AttachmentChip = memo(function AttachmentChip({ sid, a }: { sid: string | null; a: Attachment }) {
  const badge = formatUploadBadge({ ...a.meta, filename: a.name, content_type: a.contentType, pages: a.meta?.pages ?? a.pages });
  const Icon = LANE_ICON[badge.lane];
  const showThumb = badge.lane === "image" && a.status === "ready" && !!a.id;
  return (
    <div
      className="group flex max-w-[280px] items-center gap-2 rounded-xl border border-line bg-panel py-1.5 pl-1.5 pr-1.5"
      data-lane={badge.lane}
    >
      {showThumb ? (
        <LazyAuthImage
          artifactId={a.id!}
          displayArtifactId={a.meta?.display_artifact_id}
          filename={a.name}
          origWidth={a.meta?.orig_width}
          origHeight={a.meta?.orig_height}
          className="h-9 w-9"
        />
      ) : (
        <div
          className={clsx(
            "flex h-9 w-9 shrink-0 items-center justify-center rounded-lg",
            a.status === "failed" ? "bg-danger/10 text-danger" : LANE_TINT[badge.lane],
          )}
        >
          {a.status === "uploading" ? <Loader2 className="h-4 w-4 animate-spin" /> : <Icon className="h-4 w-4" />}
        </div>
      )}
      <div className="min-w-0 flex-1">
        <div className="truncate text-sm font-medium text-fg" title={a.name}>
          {a.name}
        </div>
        <div className="flex min-w-0 items-center gap-1 text-2xs text-subtle">
          {a.status === "uploading" && <span>Uploading · {bytes(a.size)}</span>}
          {a.status === "ready" && (
            <>
              <Check className="h-3 w-3 shrink-0 text-success" />
              <span className="shrink-0 font-medium text-muted">{badge.label}</span>
              {badge.detail && badge.detail !== a.name && (
                <span className="truncate tabular-nums" title={badge.detail}>
                  · {badge.detail}
                </span>
              )}
              {badge.warning && (
                <span
                  className="badge badge-warn h-4 px-1.5"
                  title={`Pages ${a.meta?.scanned_pages?.join(", ")} are scanned images (OCR)`}
                >
                  {badge.warning}
                </span>
              )}
            </>
          )}
          {a.status === "processing" && (
            <>
              <Loader2 className="h-3 w-3 shrink-0 animate-spin text-info" />
              <span className="shimmer-text">{badge.lane === "document" ? "Parsing document…" : "Processing…"}</span>
            </>
          )}
          {a.status === "failed" && (
            <>
              <CircleAlert className="h-3 w-3 shrink-0 text-danger" />
              <span className="truncate text-danger" title={a.error}>
                {a.error ?? "Failed"}
              </span>
            </>
          )}
        </div>
      </div>
      <button
        type="button"
        onClick={() => sid && removeAttachment(sid, a.localId)}
        className="icon-btn h-6 w-6 shrink-0"
        aria-label={`Remove ${a.name}`}
      >
        <X className="h-3.5 w-3.5" />
      </button>
    </div>
  );
});

/** Inline banner for files the server rejected (4xx: password-protected PDF, corrupt image…). */
function RejectedBanner({ attachments }: { attachments: Attachment[] }) {
  const rejected = attachments.filter((a) => a.status === "failed" && a.errorStatus !== undefined && a.errorStatus >= 400 && a.errorStatus < 500);
  if (!rejected.length) return null;
  return (
    <div role="alert" className="mx-3 mt-3 flex items-start gap-2 rounded-lg border border-danger/30 bg-danger/[0.06] px-3 py-2 text-sm text-danger">
      <CircleAlert className="mt-0.5 h-3.5 w-3.5 shrink-0" />
      <div className="min-w-0">
        {rejected.map((a) => (
          <div key={a.localId} className="break-words">
            <span className="font-medium">{a.name}</span> couldn&apos;t be processed: {a.error ?? "rejected by the server"}
          </div>
        ))}
        <div className="mt-0.5 text-xs opacity-80">Remove it and upload an unlocked / valid file.</div>
      </div>
    </div>
  );
}

// ------------------------------------------------------------------ pending queue dock

const MODE_ICON: Record<string, typeof Clock3> = {
  next_iter: Repeat,
  after_turn: Clock3,
  force_steer: CornerDownRight,
};

function QueueRow({ sid, item }: { sid: string; item: PendingItem }) {
  const [editing, setEditing] = useState(false);
  const [text, setText] = useState(item.content);
  // One-shot guard: Enter / Escape end the edit, and the `blur` the browser fires when
  // the input unmounts right after must neither save twice nor save an abandoned edit.
  const guardRef = useRef<EditGuard | null>(null);
  if (!guardRef.current) guardRef.current = createEditGuard();
  const guard = guardRef.current;
  const modeKey = item.injection_mode in MODE_ICON ? item.injection_mode : "next_iter";
  const Icon = MODE_ICON[modeKey];
  const label = queueModeLabel(modeKey);
  const steer = item.injection_mode === "force_steer";
  // Always (re)start editing from the item's *current* content: it may have been edited
  // since mount (refreshQueue) or a previous edit may have been abandoned.
  const startEdit = () => {
    guard.start();
    setText(item.content);
    setEditing(true);
  };
  const finish = (commit: boolean) => {
    const ended = guard.finish(commit, text, item.content, (v) => void patchQueueItem(sid, item.id, { content: v }));
    if (!ended) return;
    setEditing(false);
    setText(item.content);
  };
  const toggleTitle = steer
    ? "Steering: injected into the running step"
    : item.injection_mode === "after_turn"
      ? "Runs after this turn — click to add it at the next step instead"
      : "Added at the next step — click to run it after this turn instead";
  return (
    <li className="group flex items-center gap-2 px-3 py-1.5">
      <button
        type="button"
        disabled={steer}
        onClick={() => patchQueueItem(sid, item.id, { injection_mode: item.injection_mode === "after_turn" ? "next_iter" : "after_turn" })}
        title={toggleTitle}
        aria-label={`Timing: ${label}. ${steer ? "" : "Click to change."}`.trim()}
        className={clsx(
          "inline-flex h-6 shrink-0 items-center gap-1 rounded-md border px-1.5 text-2xs font-medium",
          steer ? "border-warn/40 text-warn" : "border-line text-muted hover:bg-hover hover:text-fg",
        )}
      >
        <Icon className="h-3 w-3" />
        {label}
      </button>
      {editing ? (
        <input
          autoFocus
          value={text}
          aria-label="Edit queued message"
          onChange={(e) => setText(e.target.value)}
          onBlur={() => finish(true)}
          onKeyDown={(e) => {
            if (isSubmitEnter(e)) {
              e.preventDefault();
              finish(true);
            } else if (isPlainEscape(e)) {
              e.preventDefault();
              e.stopPropagation();
              finish(false);
            }
          }}
          className="field min-w-0 flex-1 rounded-md border-accent/50 px-2 py-0.5 text-base sm:text-sm"
        />
      ) : (
        <span className="min-w-0 flex-1 truncate text-sm text-fg" title={item.content} onDoubleClick={startEdit}>
          {item.content}
        </span>
      )}
      <div className="flex shrink-0 items-center opacity-60 transition-opacity focus-within:opacity-100 group-hover:opacity-100">
        <button type="button" className="icon-btn h-6 w-6" title="Edit" aria-label="Edit queued message" onClick={startEdit}>
          <Pencil className="h-3.5 w-3.5" />
        </button>
        {!steer && (
          <button
            type="button"
            className="icon-btn h-6 w-6 hover:text-warn"
            title="Steer now — inject into the running step"
            aria-label="Steer now"
            onClick={() => steerQueueItem(sid, item.id)}
          >
            <CornerDownRight className="h-3.5 w-3.5" />
          </button>
        )}
        <button
          type="button"
          className="icon-btn h-6 w-6 hover:text-danger"
          title="Remove"
          aria-label="Remove queued message"
          onClick={() => deleteQueueItem(sid, item.id)}
        >
          <Trash2 className="h-3.5 w-3.5" />
        </button>
      </div>
    </li>
  );
}

const QueueDock = memo(function QueueDock({ sid, queue }: { sid: string; queue: PendingItem[] }) {
  if (!queue.length) return null;
  return (
    <div className="mx-3 -mb-px overflow-hidden rounded-t-xl border border-b-0 border-line bg-panel/95 backdrop-blur animate-fadeIn">
      <div className="flex items-center gap-1.5 border-b border-line/70 px-3 py-1.5 text-xs font-medium text-muted">
        <ListPlus className="h-3.5 w-3.5" />
        {queue.length} queued message{queue.length === 1 ? "" : "s"}
      </div>
      <ul className="max-h-40 overflow-y-auto py-0.5">
        {queue.map((q) => (
          <QueueRow key={q.id} sid={sid} item={q} />
        ))}
      </ul>
    </div>
  );
});

/** Split-button menu next to "Add to queue": when the queued message is delivered. */
function QueueModeMenu({ dim = false }: { dim?: boolean }) {
  const queueMode = useStore((s) => s.queueMode);
  const [open, setOpen] = useState(false);
  const wrapRef = useRef<HTMLDivElement>(null);
  const menuRef = useRef<HTMLDivElement>(null);
  const triggerRef = useRef<HTMLButtonElement>(null);
  const close = useCallback(() => setOpen(false), []);
  useClickOutside(wrapRef, close, open);
  const { onKeyDown, onBlur } = useMenuKeyboard(menuRef, triggerRef, open, close);
  return (
    <div ref={wrapRef} className="relative">
      <button
        ref={triggerRef}
        type="button"
        aria-haspopup="menu"
        aria-expanded={open}
        aria-label={`Queue timing: ${QUEUE_MODE_LABEL[queueMode]}`}
        title={`Queue timing: ${QUEUE_MODE_LABEL[queueMode]}`}
        onClick={() => setOpen((o) => !o)}
        className={clsx(
          // Right half of the Send capsule; the 1×16px divider is vertically centred.
          "relative flex h-8 items-center justify-center rounded-r-full pl-1.5 pr-2 transition-colors",
          "before:absolute before:left-0 before:top-2 before:h-4 before:w-px",
          dim ? "bg-fg/10 text-muted before:bg-fg/15 hover:bg-fg/15" : "bg-fg text-bg before:bg-bg/20 hover:bg-fg/85",
        )}
      >
        <ChevronDown className="h-3 w-3" />
      </button>
      {open && (
        <div ref={menuRef} role="menu" aria-label="Queue timing" onKeyDown={onKeyDown} onBlur={onBlur} className="menu bottom-full right-0 mb-2 w-64 p-1">
          {(["next_iter", "after_turn"] as const).map((m) => {
            const MIcon = MODE_ICON[m];
            const selected = queueMode === m;
            return (
              <button
                key={m}
                type="button"
                role="menuitemradio"
                aria-checked={selected}
                onClick={() => {
                  setState({ queueMode: m });
                  close();
                  triggerRef.current?.focus({ preventScroll: true });
                }}
                className="menu-item py-2"
              >
                <MIcon className={clsx("h-4 w-4 shrink-0", selected ? "text-accent" : "text-subtle")} />
                <span className="min-w-0 flex-1">
                  <span className="block font-medium">{QUEUE_MODE_LABEL[m]}</span>
                  <span className="block text-xs text-subtle">{QUEUE_MODE_HINT[m]}</span>
                </span>
                {selected && <Check className="h-4 w-4 shrink-0 text-accent" />}
              </button>
            );
          })}
        </div>
      )}
    </div>
  );
}

// ------------------------------------------------------------------ composer

const EMPTY_QUEUE: PendingItem[] = [];
const EMPTY_ATTS: Attachment[] = [];

export function Composer({ session, autoFocus }: { session: Session | null; autoFocus?: boolean }) {
  const sid = session?.id ?? null;
  const value = useStore((s) => (sid ? (s.per[sid]?.draft ?? "") : s.homeDraft));
  const queue = useStore((s) => (sid ? (s.per[sid]?.queue ?? EMPTY_QUEUE) : EMPTY_QUEUE));
  const attachments = useStore((s) => (sid ? (s.per[sid]?.attachments ?? EMPTY_ATTS) : EMPTY_ATTS));
  const queueMode = useStore((s) => s.queueMode);
  const busy = isBusy(session);
  const waiting = session?.status === "waiting_hitl";
  const activeTurnId = waiting ? (session?.active_turn_id ?? null) : null;
  const liveHitl = useStore((s) => (sid && activeTurnId ? (s.per[sid]?.live[activeTurnId]?.hitl ?? null) : null));
  const hitlPath = useStore((s) => (waiting && !liveHitl && sid ? (s.per[sid]?.tree?.active_path ?? null) : null));
  const hitl = useMemo(() => {
    if (!waiting || !activeTurnId) return null;
    if (liveHitl) return liveHitl;
    if (!hitlPath?.length || !sid) return null;
    return pendingHitl(getState().per[sid], session);
  }, [waiting, activeTurnId, liveHitl, hitlPath, sid, session]);
  const fileRef = useRef<HTMLInputElement>(null);
  const taRef = useRef<HTMLTextAreaElement>(null);
  const [sending, setSending] = useState(false);
  const sendingRef = useRef(false);
  const stopKey = useMemo(() => shortcutLabel("."), []);

  const setValue = (v: string) => (sid ? patchRt(sid, () => ({ draft: v })) : setState({ homeDraft: v }));
  const ctl = composerControls({ busy, waiting, hasText: !!value.trim(), hitl });

  useEffect(() => {
    const ta = taRef.current;
    if (!ta) return;
    ta.style.height = "auto";
    ta.style.height = `${Math.min(240, ta.scrollHeight)}px`;
  }, [value]);

  useEffect(() => {
    if (autoFocus) taRef.current?.focus();
  }, [autoFocus, sid]);

  const submit = async (mode?: "force_steer") => {
    if (!value.trim() || sendingRef.current) return;
    sendingRef.current = true;
    setSending(true);
    const text = value;
    try {
      if (!mode && ctl.sendAction === "answer" && sid && session?.active_turn_id) {
        // waiting_hitl on an ask_user question: the composer text IS the answer —
        // never park it in the queue while the question stays unanswered.
        const ok = await answerHitl(sid, session.active_turn_id, text, "approve");
        if (ok) patchRt(sid, () => ({ draft: "" }));
        return;
      }
      const ok = await send(text, mode ? { mode } : {});
      if (ok) {
        const cur = getState().activeSid;
        if (cur) patchRt(cur, () => ({ draft: "" }));
        setState({ homeDraft: "" });
      }
    } finally {
      sendingRef.current = false;
      setSending(false);
      taRef.current?.focus();
    }
  };

  const SendIcon = ctl.sendAction === "queue" ? ListPlus : ArrowUp;

  return (
    <div className="mx-auto w-full max-w-reading px-4 pb-4 sm:px-6">
      {sid && <QueueDock sid={sid} queue={queue} />}
      <div
        data-testid="composer-shell"
        data-state={waiting ? "waiting" : busy ? "busy" : "idle"}
        className="composer-shell relative rounded-2xl border border-line bg-elev shadow-float dark:border-white/[0.08]"
      >
        {/* Busy: a thin accent progress hairline along the top inner edge (matches the TopBar). */}
        {busy && !waiting && <div className="progress-hairline absolute inset-x-6 top-0" aria-hidden />}
        {/* Waiting on the user: an amber edge strip + label instead of recolouring the border. */}
        {waiting && (
          <>
            <div className="absolute inset-y-3 left-0 w-[3px] rounded-r-full bg-warn" aria-hidden />
            <div className="flex items-center gap-1.5 px-4 pt-2.5 text-2xs font-medium text-warn">
              <span className="h-1.5 w-1.5 rounded-full bg-warn" aria-hidden />
              Needs your answer
            </div>
          </>
        )}
        <RejectedBanner attachments={attachments} />
        {attachments.length > 0 && (
          <div className="flex flex-wrap gap-2 px-3 pt-3">
            {attachments.map((a) => (
              <AttachmentChip key={a.localId} sid={sid} a={a} />
            ))}
          </div>
        )}
        <textarea
          ref={taRef}
          value={value}
          rows={1}
          onChange={(e) => setValue(e.target.value)}
          onKeyDown={(e) => {
            if (isSubmitEnter(e)) {
              e.preventDefault();
              void submit();
            }
          }}
          onPaste={(e) => {
            const files = extractClipboardFiles(e.clipboardData);
            if (files.length) {
              e.preventDefault();
              void uploadFiles(files);
            }
          }}
          placeholder={ctl.placeholder}
          aria-label="Message"
          className={clsx(
            "block max-h-60 w-full resize-none bg-transparent px-4 pb-2 text-base leading-6 text-fg sm:text-md outline-none placeholder:text-subtle",
            waiting ? "pt-1.5" : "pt-3.5",
          )}
        />
        <div className="flex items-center gap-1 px-3 pb-2 pt-1">
          <input
            ref={fileRef}
            type="file"
            multiple
            hidden
            accept={ACCEPTED_UPLOADS}
            onChange={(e) => {
              void uploadFiles([...(e.target.files ?? [])]);
              e.target.value = "";
            }}
          />
          <button type="button" className="icon-btn-round shrink-0 -ml-1" title={`Attach files — ${UPLOAD_HINT}`} aria-label="Attach files" onClick={() => fileRef.current?.click()}>
            <Paperclip className="h-4 w-4" />
          </button>
          <TurnOptionsBar />
          <div className="ml-auto flex shrink-0 items-center gap-1.5" data-testid="composer-actions">
            {ctl.showSteer && (
              <button
                type="button"
                className="btn-round btn-outline text-warn hover:text-warn"
                title="Interrupt and inject now"
                onClick={() => submit("force_steer")}
              >
                <CornerDownRight className="h-3.5 w-3.5" /> <span className="hidden sm:inline">Steer</span>
              </button>
            )}
            {ctl.showStop && (
              <button
                type="button"
                data-testid="composer-stop"
                onClick={() => sid && cancelTurn(sid)}
                className={clsx(
                  "flex h-8 w-8 shrink-0 items-center justify-center rounded-full transition-[opacity,transform] hover:opacity-85 active:scale-[0.98] motion-reduce:active:scale-100",
                  ctl.stopPrimary ? "bg-fg text-bg" : "border border-line text-fg hover:bg-hover",
                )}
                title={`${ctl.stopLabel} (${stopKey})`}
                aria-label={ctl.stopLabel}
                aria-keyshortcuts="Meta+. Control+."
              >
                <Square className="h-3 w-3 fill-current" />
              </button>
            )}
            {ctl.showSend && (
              <div className="flex h-8 items-center">
                <button
                  type="button"
                  data-testid="composer-send"
                  onClick={() => submit()}
                  disabled={!value.trim() || sending}
                  className={clsx(
                    // Refined disabled state: a quiet tinted capsule, not an opacity-faded blob.
                    "flex h-8 items-center justify-center bg-fg text-bg transition-[background-color,color,transform] hover:bg-fg/85 active:scale-[0.98] motion-reduce:active:scale-100",
                    "disabled:cursor-default disabled:bg-fg/10 disabled:text-subtle disabled:active:scale-100",
                    ctl.showQueueMode ? "rounded-l-full pl-2.5 pr-1.5" : "w-8 rounded-full",
                  )}
                  title={ctl.showQueueMode ? `${ctl.sendLabel} · ${QUEUE_MODE_LABEL[queueMode]}` : ctl.sendLabel}
                  aria-label={ctl.sendLabel}
                >
                  {sending ? <Loader2 className="h-4 w-4 animate-spin" /> : <SendIcon className="h-4 w-4" />}
                </button>
                {ctl.showQueueMode && <QueueModeMenu dim={!value.trim() || sending} />}
              </div>
            )}
          </div>
        </div>
      </div>
      <div className="mt-2 text-center text-2xs text-subtle/80">
        Verify important figures against source records.
      </div>
    </div>
  );
}
