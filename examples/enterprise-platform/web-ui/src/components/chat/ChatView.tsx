import { useEffect, useLayoutEffect, useRef, useState, type DragEvent } from "react";
import clsx from "clsx";
import { AlertTriangle, ArrowDown, ArrowUpRight, BarChart3, FileSearch, FileSpreadsheet, RefreshCw, ScrollText, UploadCloud, WifiOff } from "lucide-react";
import { connectionNotice } from "@/lib/connection";
import { useDelayedFlag } from "@/lib/hooks";
import { scrollBehavior } from "@/lib/interaction";
import { ACCEPTED_UPLOADS } from "@/lib/uploads";
import { availableQuickStarts, greeting, type QuickStartIcon } from "@/lib/welcome";
import { getState, isBusy, patchRt, setState, useActiveSession, useStore } from "@/store/store";
import { reconnectNow, retrySession, uploadFiles } from "@/store/actions";
import { Composer } from "./Composer";
import { ConnectedMessageList } from "./Messages";

const ICONS: Record<QuickStartIcon, typeof ScrollText> = {
  compare: ScrollText,
  policy: FileSearch,
  chart: BarChart3,
  file: FileSpreadsheet,
};

/** Put a suggestion into the composer (editable before sending) and focus it. */
function fillComposer(text: string) {
  const sid = getState().activeSid;
  if (sid) patchRt(sid, () => ({ draft: text }));
  else setState({ homeDraft: text });
  requestAnimationFrame(() => {
    const ta = document.querySelector<HTMLTextAreaElement>('[data-testid="composer-anchor"] textarea');
    if (!ta) return;
    ta.focus();
    ta.setSelectionRange(ta.value.length, ta.value.length);
  });
}

function Welcome() {
  const me = useStore((s) => s.me);
  const fileRef = useRef<HTMLInputElement>(null);
  const starts = availableQuickStarts(me?.capabilities.domain_agents.length ?? 0);
  const filePrompt = starts.find((q) => q.upload)?.prompt ?? "";
  const first = me?.display_name.split(/\s+/)[0];
  return (
    <div className="mx-auto flex w-full max-w-reading flex-1 flex-col justify-center px-4 pb-8 pt-20 sm:px-6">
      {/* The page <h1> is the conversation title in the top bar. */}
      <h2 className="text-[30px] font-medium leading-tight tracking-[-0.02em] text-fg sm:text-[34px]">
        {greeting(new Date().getHours())}
        {first ? `, ${first}` : ""}
      </h2>
      <div className="mt-8 border-t border-line/60">
        <input
          ref={fileRef}
          type="file"
          multiple
          hidden
          accept={ACCEPTED_UPLOADS}
          onChange={async (e) => {
            const files = [...(e.target.files ?? [])];
            e.target.value = "";
            if (!files.length) return;
            await uploadFiles(files);
            fillComposer(filePrompt);
          }}
        />
        <div className="divide-y divide-line/60">
          {starts.map(({ icon, title, prompt, upload }) => {
            const Icon = ICONS[icon];
            return (
              <button
                key={title}
                type="button"
                onClick={() => (upload ? fileRef.current?.click() : fillComposer(prompt))}
                className="group -mx-2 flex w-[calc(100%+1rem)] items-center gap-3 rounded-lg px-2 py-3 text-left transition-colors hover:bg-hover/60"
              >
                <Icon className="h-4 w-4 shrink-0 text-subtle transition-colors group-hover:text-fg" />
                <span className="flex min-w-0 flex-1 flex-col gap-0.5 sm:flex-row sm:items-baseline sm:gap-3">
                  <span className="shrink-0 text-ui font-medium text-fg">{title}</span>
                  <span className="truncate text-sm text-subtle">{prompt}</span>
                </span>
                <ArrowUpRight className="h-3.5 w-3.5 shrink-0 text-subtle opacity-0 transition-opacity group-hover:opacity-100 group-focus-visible:opacity-100" />
              </button>
            );
          })}
        </div>
      </div>
    </div>
  );
}

/** Calm placeholder while a conversation loads (no layout jump when messages arrive). */
function ChatSkeleton() {
  return (
    <div className="mx-auto w-full max-w-reading px-4 pb-8 pt-8 sm:px-6" aria-busy="true" aria-label="Loading conversation" role="status">
      <div className="flex justify-end">
        <div className="h-9 w-[46%] animate-pulse rounded-2xl bg-hover" />
      </div>
      <div className="mt-8 space-y-2.5">
        <div className="h-3.5 w-[88%] animate-pulse rounded bg-hover" />
        <div className="h-3.5 w-[94%] animate-pulse rounded bg-hover" />
        <div className="h-3.5 w-[62%] animate-pulse rounded bg-hover" />
      </div>
      <div className="mt-8 space-y-2.5">
        <div className="h-3.5 w-[80%] animate-pulse rounded bg-hover" />
        <div className="h-3.5 w-[70%] animate-pulse rounded bg-hover" />
      </div>
    </div>
  );
}

function LoadError({ sid, message }: { sid: string; message: string }) {
  const [retrying, setRetrying] = useState(false);
  return (
    <div className="mx-auto flex w-full max-w-reading flex-1 flex-col items-center justify-center px-6 py-16 text-center" role="alert">
      <AlertTriangle className="h-7 w-7 text-warn" />
      <h2 className="mt-3 text-md font-semibold text-fg">Couldn't load this conversation</h2>
      <p className="mt-1 max-w-sm text-sm text-subtle">{message}</p>
      <button
        type="button"
        className="btn btn-primary mt-4"
        disabled={retrying}
        onClick={async () => {
          setRetrying(true);
          try {
            await retrySession(sid);
          } finally {
            setRetrying(false);
          }
        }}
      >
        <RefreshCw className={clsx("h-3.5 w-3.5", retrying && "animate-spin")} /> Retry
      </button>
    </div>
  );
}

function ConnectionBanner() {
  const session = useActiveSession();
  const conn = useStore((s) => s.conn);
  const attempts = useStore((s) => s.connAttempts);
  const notice = connectionNotice({ conn, attempts, busy: isBusy(session), hasSession: !!session });
  if (!notice) return null;
  return (
    <div className="mx-auto w-full max-w-reading px-4 sm:px-6">
      <div
        role="status"
        className={clsx(
          "mb-2 flex items-center gap-2 rounded-lg border px-3 py-1.5 text-sm",
          notice.tone === "error"
            ? "border-danger/30 bg-danger/[0.06] text-danger"
            : "border-warn/30 bg-warn/[0.07] text-warn",
        )}
      >
        {notice.tone === "error" ? (
          <WifiOff className="h-3.5 w-3.5 shrink-0" />
        ) : (
          <span className="h-1.5 w-1.5 shrink-0 animate-pulseDot rounded-full bg-warn" />
        )}
        <span className="min-w-0 flex-1">{notice.text}</span>
        {notice.action && (
          <button type="button" className="btn btn-outline h-6 px-2 text-xs" onClick={reconnectNow}>
            <RefreshCw className="h-3 w-3" /> Reconnect
          </button>
        )}
      </div>
    </div>
  );
}

const JUMP_GAP = 200;

export function ChatView() {
  const session = useActiveSession();
  const activeSid = useStore((s) => s.activeSid);
  const loadError = useStore((s) => (s.activeSid ? (s.per[s.activeSid]?.loadError ?? null) : null));
  const treeLoaded = useStore((s) => (s.activeSid ? !!s.per[s.activeSid]?.treeLoaded : false));
  const hasContent = useStore((s) => {
    const r = s.activeSid ? s.per[s.activeSid] : undefined;
    if (!r) return false;
    return (r.tree?.active_path.length ?? 0) > 0 || Object.keys(r.live).length > 0 || !!r.optimistic;
  });
  const scrollRef = useRef<HTMLDivElement>(null);
  const contentRef = useRef<HTMLDivElement>(null);
  const stick = useRef(true);
  const jumpingRef = useRef(false);
  const lastHeightRef = useRef(0);
  const [showJump, setShowJump] = useState(false);
  const [hasNewContent, setHasNewContent] = useState(false);
  const [dragging, setDragging] = useState(false);
  const depth = useRef(0);

  const loading = !!activeSid && !treeLoaded && !loadError;
  const showSkeleton = useDelayedFlag(loading, 150);
  const empty = !activeSid || (treeLoaded && !hasContent);

  // Switching sessions always lands at the bottom.
  useLayoutEffect(() => {
    stick.current = true;
    jumpingRef.current = false;
    setShowJump(false);
    setHasNewContent(false);
    const el = scrollRef.current;
    if (el) {
      el.scrollTop = el.scrollHeight;
      lastHeightRef.current = el.scrollHeight;
    }
  }, [activeSid, treeLoaded]);

  // Track user scroll intent: immediately unstick on upward wheel or touch drag,
  // while ignoring intermediate scroll events during a smooth jump-to-bottom.
  useEffect(() => {
    const el = scrollRef.current;
    if (!el) return;
    const onScroll = () => {
      const gap = el.scrollHeight - el.scrollTop - el.clientHeight;
      if (gap < 24) {
        stick.current = true;
        jumpingRef.current = false;
        setShowJump(false);
        setHasNewContent(false);
      } else if (jumpingRef.current) {
        return;
      } else if (!stick.current) {
        setShowJump(gap > JUMP_GAP);
      } else if (gap > 80) {
        stick.current = false;
        setShowJump(gap > JUMP_GAP);
      }
    };
    const onWheel = (e: WheelEvent) => {
      jumpingRef.current = false;
      if (e.deltaY < 0) stick.current = false;
    };
    let touchY = 0;
    const onTouchStart = (e: TouchEvent) => {
      touchY = e.touches[0]?.clientY ?? 0;
    };
    const onTouchMove = (e: TouchEvent) => {
      jumpingRef.current = false;
      const y = e.touches[0]?.clientY ?? touchY;
      if (y > touchY) stick.current = false;
      touchY = y;
    };
    const onPointerDown = () => {
      if (jumpingRef.current) {
        jumpingRef.current = false;
        const gap = el.scrollHeight - el.scrollTop - el.clientHeight;
        if (gap >= 24) stick.current = false;
      }
    };
    el.addEventListener("scroll", onScroll, { passive: true });
    el.addEventListener("wheel", onWheel, { passive: true });
    el.addEventListener("touchstart", onTouchStart, { passive: true });
    el.addEventListener("touchmove", onTouchMove, { passive: true });
    el.addEventListener("pointerdown", onPointerDown, { passive: true });
    return () => {
      el.removeEventListener("scroll", onScroll);
      el.removeEventListener("wheel", onWheel);
      el.removeEventListener("touchstart", onTouchStart);
      el.removeEventListener("touchmove", onTouchMove);
      el.removeEventListener("pointerdown", onPointerDown);
    };
  }, []);

  // Follow content growth (streaming tokens, lazy images, charts, expanded drawers)
  // via ResizeObserver; when unstuck, keep showJump and hasNewContent in sync.
  useEffect(() => {
    const scroller = scrollRef.current;
    const content = contentRef.current;
    if (!scroller || !content || typeof ResizeObserver === "undefined") return;
    lastHeightRef.current = scroller.scrollHeight;
    const sync = () => {
      const prevH = lastHeightRef.current;
      const nextH = scroller.scrollHeight;
      lastHeightRef.current = nextH;
      if (jumpingRef.current) {
        const gap = nextH - scroller.scrollTop - scroller.clientHeight;
        if (gap < 24) {
          jumpingRef.current = false;
          stick.current = true;
          setShowJump(false);
          setHasNewContent(false);
        }
        return;
      }
      if (stick.current) {
        scroller.scrollTop = nextH;
        setShowJump(false);
        setHasNewContent(false);
      } else {
        const gap = nextH - scroller.scrollTop - scroller.clientHeight;
        setShowJump(gap > JUMP_GAP);
        if (prevH > 0 && nextH > prevH && gap >= 24) {
          setHasNewContent(true);
        }
      }
    };
    const ro = new ResizeObserver(sync);
    ro.observe(content);
    ro.observe(scroller);
    return () => ro.disconnect();
  }, [activeSid, loading, empty]);

  const onDragEnter = (e: DragEvent) => {
    if (!e.dataTransfer.types.includes("Files")) return;
    e.preventDefault();
    depth.current += 1;
    setDragging(true);
  };
  const onDragLeave = () => {
    depth.current = Math.max(0, depth.current - 1);
    if (!depth.current) setDragging(false);
  };
  const onDrop = (e: DragEvent) => {
    e.preventDefault();
    depth.current = 0;
    setDragging(false);
    const files = [...e.dataTransfer.files];
    if (files.length) void uploadFiles(files);
  };

  return (
    <div
      className="relative flex min-h-0 flex-1 flex-col"
      onDragEnter={onDragEnter}
      onDragOver={(e) => e.dataTransfer.types.includes("Files") && e.preventDefault()}
      onDragLeave={onDragLeave}
      onDrop={onDrop}
    >
      <div ref={scrollRef} className="flex min-h-0 flex-1 flex-col overflow-y-auto [overflow-anchor:none]">
        {loadError ? (
          <LoadError sid={activeSid!} message={loadError} />
        ) : loading ? (
          showSkeleton ? <ChatSkeleton /> : null
        ) : empty ? (
          <Welcome />
        ) : (
          <div ref={contentRef} className="mx-auto w-full max-w-reading px-4 pb-8 pt-8 sm:px-6">
            <ConnectedMessageList sid={activeSid!} session={session} />
          </div>
        )}
      </div>

      <div className="relative" data-testid="composer-anchor">
        {showJump && (
          <button
            type="button"
            onClick={() => {
              stick.current = true;
              jumpingRef.current = true;
              setShowJump(false);
              setHasNewContent(false);
              scrollRef.current?.scrollTo({ top: scrollRef.current.scrollHeight, behavior: scrollBehavior() });
            }}
            className={clsx(
              "absolute -top-12 left-1/2 z-10 flex h-8 -translate-x-1/2 items-center justify-center rounded-full border border-line bg-elev shadow-float transition-[color,transform] hover:text-fg active:scale-[0.98] motion-reduce:active:scale-100",
              hasNewContent || isBusy(session) ? "gap-1.5 px-3 text-xs font-medium text-fg" : "w-8 text-muted",
            )}
            aria-label={hasNewContent || isBusy(session) ? "Scroll to new messages" : "Scroll to latest"}
          >
            {(hasNewContent || isBusy(session)) && (
              <>
                <span className="h-1.5 w-1.5 shrink-0 animate-pulseDot rounded-full bg-accent motion-reduce:animate-none" aria-hidden />
                <span>New messages</span>
              </>
            )}
            <ArrowDown className="h-3.5 w-3.5 shrink-0" />
          </button>
        )}

        <ConnectionBanner />
        <Composer session={session} autoFocus={empty} />
      </div>

      {dragging && (
        <div className="pointer-events-none absolute inset-3 z-40 flex items-center justify-center rounded-2xl border-2 border-dashed border-accent/60 bg-bg/85 backdrop-blur-sm animate-fadeIn">
          <div className="text-center">
            <UploadCloud className="mx-auto h-9 w-9 text-accent" />
            <div className="mt-2 text-md font-semibold text-fg">Drop files to attach</div>
            <div className="mt-1 text-sm text-subtle">
              PDF, spreadsheets, documents, and images
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
