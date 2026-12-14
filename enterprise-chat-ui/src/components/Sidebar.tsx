import { memo, useEffect, useMemo, useRef, useState } from "react";
import clsx from "clsx";
import { ArrowRight, Hand, MessageSquare, PanelLeftClose, Search, SquarePen, X } from "lucide-react";
import type { Session } from "@/api/types";
import { relTime } from "@/lib/format";
import { useMediaQuery, useTick } from "@/lib/hooks";
import { NARROW_QUERY, sidebarCounts } from "@/lib/interaction";
import { isPlainEscape, isSubmitEnter, nextRovingIndex, shortcutLabel } from "@/lib/keys";
import { useOverlay } from "@/lib/overlayStack";
import { isBusy, setState, useStore } from "@/store/store";
import { newConversation, selectSession, toggleSidebar } from "@/store/actions";

export function calendarDaysDiff(nowMidnightMs: number, thenMidnightMs: number): number {
  return Math.round((nowMidnightMs - thenMidnightMs) / 86_400_000);
}

export function bucket(iso: string | null, now = new Date()): string {
  if (!iso) return "Older";
  const d = new Date(iso);
  const days = calendarDaysDiff(new Date(now.toDateString()).getTime(), new Date(d.toDateString()).getTime());
  if (days <= 0) return "Today";
  if (days === 1) return "Yesterday";
  if (days < 7) return "Previous 7 days";
  if (days < 30) return "Previous 30 days";
  return "Older";
}

export function sessionRowStatus(s: Session, active: boolean, unread: boolean): "waiting" | "running" | "unread" | null {
  if (s.status === "waiting_hitl") return "waiting";
  if (isBusy(s)) return "running";
  if (unread && !active) return "unread";
  return null;
}

const SR_STATUS = { waiting: ", needs your input", running: ", agent working", unread: ", new response" } as const;

const SessionRow = memo(function SessionRow({
  s,
  active,
  highlighted = false,
}: {
  s: Session;
  active: boolean;
  highlighted?: boolean;
}) {
  const unread = useStore((st) => !!st.per[s.id]?.unread);
  const status = sessionRowStatus(s, active, unread);
  const btnRef = useRef<HTMLButtonElement>(null);
  useEffect(() => {
    if (highlighted) btnRef.current?.scrollIntoView({ block: "nearest" });
  }, [highlighted]);
  return (
    <button
      ref={btnRef}
      type="button"
      onClick={() => void selectSession(s.id)}
      className={clsx(
        // 32px rhythm (matches .btn / .icon-btn). Active uses a calm fill + medium weight.
        "group relative flex min-h-8 w-full items-center gap-2 rounded-lg px-2.5 py-1.5 text-left text-ui transition-colors",
        active
          ? "bg-fg/[0.07] font-medium text-fg dark:bg-white/[0.08]"
          : highlighted
            ? "bg-fg/[0.05] text-fg dark:bg-white/[0.06]"
            : "text-muted hover:bg-fg/[0.04] hover:text-fg dark:hover:bg-white/[0.04]",
      )}
      aria-current={active ? "page" : undefined}
      data-highlighted={highlighted || undefined}
      data-status={status ?? undefined}
    >
      <span className={clsx("min-w-0 flex-1 truncate", (status === "unread" || status === "waiting") && !active && "text-fg")}>
        {s.title}
      </span>
      {status === "waiting" ? (
        <span className="badge badge-warn px-1.5">Needs input</span>
      ) : status === "running" ? (
        <span className="flex shrink-0 items-center gap-1 text-2xs font-medium text-accent">
          <span className="relative flex h-1.5 w-1.5">
            <span className="absolute inline-flex h-full w-full animate-ping rounded-full bg-accent opacity-60 motion-reduce:animate-none" />
            <span className="relative inline-flex h-1.5 w-1.5 rounded-full bg-accent" />
          </span>
          Working
        </span>
      ) : status === "unread" ? (
        <span className="h-1.5 w-1.5 shrink-0 rounded-full bg-accent" aria-hidden />
      ) : (
        <span className="shrink-0 text-2xs tabular-nums text-subtle opacity-0 transition-opacity group-hover:opacity-100 group-focus-visible:opacity-100 [@media(hover:none)]:opacity-100">
          {relTime(s.updated_at)}
        </span>
      )}
      {status && <span className="sr-only">{SR_STATUS[status]}</span>}
    </button>
  );
});

export function Sidebar() {
  useTick(30_000);
  const open = useStore((s) => s.sidebarOpen);
  const sessions = useStore((s) => s.sessions);
  const loaded = useStore((s) => s.sessionsLoaded);
  const activeSid = useStore((s) => s.activeSid);
  // In the store (not local state) so an identity switch / sign-out clears it.
  const query = useStore((s) => s.sidebarQuery);
  const setQuery = (v: string) => setState({ sidebarQuery: v });
  const asideRef = useRef<HTMLElement>(null);
  const newBtnRef = useRef<HTMLButtonElement>(null);
  const searchRef = useRef<HTMLInputElement>(null);
  const [highlightIdx, setHighlightIdx] = useState(-1);
  const searchKey = useMemo(() => shortcutLabel("K"), []);
  const newChatKey = useMemo(() => shortcutLabel("O", { shift: true }), []);
  const sidebarKey = useMemo(() => shortcutLabel("\\"), []);

  // Closed sidebar (off-canvas drawer or 0-width column) must not be tabbable or announced.
  // Live breakpoint subscription: rotating a tablet / resizing flips overlay ↔ docked
  // mode, and focus trapping + Escape must follow immediately.
  const narrow = useMediaQuery(NARROW_QUERY);
  useEffect(() => {
    const el = asideRef.current;
    if (!el) return;
    el.inert = !open;
    if (!open && el.contains(document.activeElement)) {
      document.querySelector<HTMLElement>("[data-sidebar-open]")?.focus({ preventScroll: true });
    }
  }, [open]);
  // Narrow screens: the drawer is modal-ish — focus moves in, Escape (via the shared
  // overlay stack, so only when nothing is stacked above it) closes it.
  useOverlay(open && narrow, toggleSidebar, { trapRef: asideRef, initialFocusRef: newBtnRef, restoreFocus: false });

  const groups = useMemo(() => {
    const q = query.trim().toLowerCase();
    const list = (q ? sessions.filter((s) => s.title.toLowerCase().includes(q)) : sessions)
      .slice()
      .sort((a, b) => (b.updated_at ?? "").localeCompare(a.updated_at ?? ""));
    const out: { label: string; items: Session[] }[] = [];
    for (const s of list) {
      const label = bucket(s.updated_at);
      const g = out.find((x) => x.label === label);
      if (g) g.items.push(s);
      else out.push({ label, items: [s] });
    }
    return out;
  }, [sessions, query]);

  const flatSessions = useMemo(() => groups.flatMap((g) => g.items), [groups]);

  useEffect(() => {
    setHighlightIdx(query.trim() && flatSessions.length > 0 ? 0 : -1);
  }, [query, flatSessions.length]);

  const highlightedId = highlightIdx >= 0 ? (flatSessions[highlightIdx]?.id ?? null) : null;
  const focusComposer = () =>
    requestAnimationFrame(() =>
      document.querySelector<HTMLTextAreaElement>('textarea[aria-label="Message"]')?.focus(),
    );

  const { bgRunning, bgWaiting } = sidebarCounts(sessions, activeSid);

  return (
    <>
      {open && <div className="fixed inset-0 z-30 bg-black/30 md:hidden" onClick={toggleSidebar} aria-hidden />}
      <aside
        ref={asideRef}
        aria-hidden={!open || undefined}
        className={clsx(
          "z-40 flex h-full shrink-0 flex-col border-r border-line/60 bg-panel transition-[width,transform] duration-200 motion-reduce:transition-none",
          "fixed inset-y-0 left-0 w-[268px] md:static",
          open ? "translate-x-0 md:w-[268px]" : "-translate-x-full md:w-0 md:translate-x-0 md:overflow-hidden md:border-r-0",
        )}
        aria-label="Conversations"
      >
        <div className="flex h-14 shrink-0 items-center justify-between px-3">
          <div className="flex items-center gap-2 pl-1">
            <img src="/favicon.svg" alt="" className="h-6 w-6" />
            <span className="text-ui font-semibold tracking-tight text-fg">EnterpriseChat</span>
          </div>
          <button
            type="button"
            className="icon-btn"
            onClick={toggleSidebar}
            title={`Close sidebar (${sidebarKey})`}
            aria-label="Close sidebar"
            aria-keyshortcuts="Meta+\ Control+\ Meta+B Control+B"
          >
            <PanelLeftClose className="h-4 w-4" />
          </button>
        </div>

        <div className="space-y-2 px-3 pb-2">
          <button
            ref={newBtnRef}
            type="button"
            onClick={newConversation}
            title={`New conversation (${newChatKey})`}
            aria-keyshortcuts="Meta+Shift+O Control+Shift+O"
            className="group/new btn h-9 w-full justify-start px-2.5 text-fg hover:bg-fg/[0.05] dark:hover:bg-white/[0.05]"
          >
            <SquarePen className="h-4 w-4 text-muted transition-colors group-hover/new:text-fg" /> New conversation
            <kbd className="ml-auto hidden rounded border border-line px-1 font-sans text-2xs font-medium text-subtle opacity-0 transition-opacity group-hover/new:opacity-100 group-focus-visible/new:opacity-100 md:inline">
              {newChatKey}
            </kbd>
          </button>
          <label className="flex h-8 items-center gap-2 rounded-lg border border-transparent px-2.5 text-sm text-subtle transition-[border-color,box-shadow,background-color] hover:bg-fg/[0.04] focus-within:border-accent/45 focus-within:bg-elev focus-within:shadow-[var(--field-halo)]">
            <Search className="h-3.5 w-3.5 shrink-0" />
            <input
              ref={searchRef}
              id="sidebar-search"
              value={query}
              onChange={(e) => setQuery(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === "ArrowDown" || e.key === "ArrowUp") {
                  const next = nextRovingIndex(highlightIdx, flatSessions.length, e.key);
                  if (next >= 0) {
                    e.preventDefault();
                    setHighlightIdx(next);
                  }
                } else if (isSubmitEnter(e) && highlightIdx >= 0 && flatSessions[highlightIdx]) {
                  e.preventDefault();
                  void selectSession(flatSessions[highlightIdx].id);
                  focusComposer();
                } else if (isPlainEscape(e)) {
                  if (query) {
                    e.preventDefault();
                    e.stopPropagation();
                    setQuery("");
                  } else {
                    searchRef.current?.blur();
                    if (!narrow) {
                      e.preventDefault();
                      e.stopPropagation();
                      focusComposer();
                    }
                  }
                }
              }}
              aria-label="Search conversations"
              aria-keyshortcuts="Meta+K Control+K"
              placeholder="Search conversations"
              className="peer min-w-0 flex-1 bg-transparent text-base text-fg outline-none placeholder:text-subtle sm:text-sm"
            />
            {!query && (
              <kbd className="hidden shrink-0 rounded border border-line px-1 font-sans text-2xs font-medium text-subtle peer-focus:invisible md:inline">
                {searchKey}
              </kbd>
            )}
            {query && (
              <button
                type="button"
                onClick={() => {
                  setQuery("");
                  searchRef.current?.focus();
                }}
                aria-label="Clear search"
                className="flex h-5 w-5 shrink-0 items-center justify-center rounded-md text-subtle transition-colors hover:bg-hover hover:text-fg"
              >
                <X className="h-3.5 w-3.5" />
              </button>
            )}
          </label>
        </div>

        <nav className="min-h-0 flex-1 overflow-y-auto px-2 pb-3">
          {!loaded && (
            <div className="space-y-2 px-2 pt-2">
              {[70, 55, 80, 60].map((w, i) => (
                <div key={i} className="h-4 animate-pulse rounded bg-hover" style={{ width: `${w}%` }} />
              ))}
            </div>
          )}
          {loaded && !sessions.length && (
            <div className="flex flex-col items-center px-4 pt-10 text-center text-sm text-subtle">
              <MessageSquare className="mb-2 h-5 w-5" />
              Your conversations will appear here.
            </div>
          )}
          {loaded && sessions.length > 0 && !groups.length && (
            <div className="flex flex-col items-center gap-2 px-3 pt-6 text-center text-sm text-subtle">
              <div>No conversations match “{query}”.</div>
              <button
                type="button"
                className="btn btn-outline h-7 px-2.5 text-xs"
                onClick={() => {
                  setQuery("");
                  searchRef.current?.focus();
                }}
              >
                Clear search
              </button>
            </div>
          )}
          {groups.map((g) => (
            <div key={g.label} className="mt-3 first:mt-1">
              <div className="px-2.5 pb-1 text-2xs font-medium text-subtle">{g.label}</div>
              {g.items.map((s) => (
                <SessionRow key={s.id} s={s} active={s.id === activeSid} highlighted={s.id === highlightedId} />
              ))}
            </div>
          ))}
        </nav>

        {(bgWaiting.length > 0 || bgRunning > 0) && (
          <div className="border-t border-line/60 py-1.5" data-testid="sidebar-footer">
            {bgWaiting.length > 0 && (
              <button
                type="button"
                onClick={() => void selectSession(bgWaiting[0].id)}
                className="flex w-full items-center gap-2 px-4 py-1.5 text-left text-xs font-medium text-warn hover:bg-fg/[0.04]"
              >
                <Hand className="h-3.5 w-3.5 shrink-0" />
                <span className="flex-1">
                  {bgWaiting.length} conversation{bgWaiting.length === 1 ? " needs" : "s need"} your input
                </span>
                <ArrowRight className="h-3.5 w-3.5 shrink-0" />
              </button>
            )}
            {bgRunning > 0 && (
              <div className="flex items-center gap-2 px-4 py-1.5 text-xs text-muted">
                <span className="h-1.5 w-1.5 animate-pulseDot rounded-full bg-accent motion-reduce:animate-none" />
                {bgRunning} working in background
              </div>
            )}
          </div>
        )}
      </aside>
    </>
  );
}
