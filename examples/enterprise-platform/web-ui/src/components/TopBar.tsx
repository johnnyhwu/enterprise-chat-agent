import { useCallback, useMemo, useRef, useState } from "react";
import clsx from "clsx";
import {
  BookOpen,
  Check,
  ChevronDown,
  ChevronRight,
  FolderOpen,
  GitBranch,
  Keyboard,
  Layers,
  Loader2,
  LogIn,
  Moon,
  PanelLeftOpen,
  Plug,
  Sun,
  UserRoundCog,
} from "lucide-react";
import { DEV_IDENTITIES, devIdentitiesEnabled, getToken } from "@/api/client";
import { DISCONNECTED_AFTER } from "@/lib/connection";
import { initials, short } from "@/lib/format";
import { useClickOutside, useMenuKeyboard } from "@/lib/hooks";
import { lockState } from "@/lib/interaction";
import { modEnterLabel, shortcutLabel } from "@/lib/keys";
import { isBusy, setState, useActiveSession, useStore } from "@/store/store";
import { switchBranch, switchIdentity, toggleSidebar, toggleTheme } from "@/store/actions";
import { Tip } from "./ui/Tooltip";

// ------------------------------------------------------------------ connection + model

function ConnectionIndicator() {
  const conn = useStore((s) => s.conn);
  const resumed = useStore((s) => s.resumedFrom);
  const active = useStore((s) => s.activeSid);
  const failed = useStore((s) => s.connAttempts >= DISCONNECTED_AFTER);
  if (!active) return null;
  const meta = {
    live: { dot: "bg-emerald-500", label: "Live", tip: resumed ? "Live updates connected (caught up)" : "Live updates connected" },
    connecting: { dot: "bg-amber-500 animate-pulseDot", label: "Connecting", tip: "Connecting to live updates…" },
    reconnecting: { dot: "bg-amber-500 animate-pulseDot", label: "Reconnecting", tip: "Connection interrupted — resuming where it left off" },
    offline: failed
      ? { dot: "bg-red-500", label: "Offline", tip: "Disconnected — use Reconnect below the conversation" }
      : { dot: "bg-subtle", label: "Offline", tip: "Not connected" },
  }[conn];
  return (
    <Tip label={meta.tip}>
      <span
        role="status"
        aria-label={`Connection: ${meta.label}`}
        className="inline-flex h-6 items-center gap-1.5 px-1.5 text-2xs font-medium leading-none text-subtle"
      >
        <span className={clsx("h-1.5 w-1.5 rounded-full", meta.dot)} />
        <span className="hidden sm:inline">{meta.label}</span>
      </span>
    </Tip>
  );
}

function ModelBadge() {
  const me = useStore((s) => s.me);
  const health = useStore((s) => s.health);
  const label = import.meta.env.VITE_MODEL_LABEL || "Assistant";
  const mode = health?.dispatch_mode ?? me?.dispatch_mode;
  return (
    <Tip label={`Dispatch: ${mode ?? "unknown"}${health ? ` · v${health.version} · ${health.storage}` : ""}`}>
      <span className="hidden px-1.5 text-xs text-subtle lg:inline-flex">
        {label}
      </span>
    </Tip>
  );
}

// ------------------------------------------------------------------ branch selector

function BranchSelect() {
  const session = useActiveSession();
  const tree = useStore((s) => (s.activeSid ? s.per[s.activeSid]?.tree : null));
  const [open, setOpen] = useState(false);
  const [switching, setSwitching] = useState(false);
  const switchingRef = useRef(false);
  const ref = useRef<HTMLDivElement>(null);
  const menuRef = useRef<HTMLDivElement>(null);
  const triggerRef = useRef<HTMLButtonElement>(null);
  const close = useCallback(() => setOpen(false), []);
  useClickOutside(ref, close, open);
  const { onKeyDown, onBlur } = useMenuKeyboard(menuRef, triggerRef, open, close);
  const branches = tree?.branches ?? [];
  if (!session || branches.length < 2) return null;
  const activeIdx = Math.max(0, branches.findIndex((b) => b.is_active));
  const lock = lockState(session);
  const disabled = lock.locked || switching;
  const pick = async (branchId: string) => {
    if (switchingRef.current || lockState(session).locked) return;
    switchingRef.current = true;
    setSwitching(true);
    try {
      await switchBranch(session.id, branchId);
    } finally {
      switchingRef.current = false;
      setSwitching(false);
    }
  };
  return (
    <div ref={ref} className="relative">
      <button
        ref={triggerRef}
        type="button"
        disabled={disabled}
        aria-busy={switching || undefined}
        aria-haspopup="menu"
        aria-expanded={open}
        onClick={() => setOpen((o) => !o)}
        className="btn btn-ghost h-8 gap-1 rounded-lg px-2.5 text-xs"
        title={lock.reason ?? (switching ? "Switching branch…" : "Switch branch")}
      >
        {switching ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <GitBranch className="h-3.5 w-3.5" />}
        <span className="sr-only sm:not-sr-only">Branch </span>
        {activeIdx + 1}/{branches.length}
        <ChevronDown className="h-3 w-3" />
      </button>
      {open && (
        <div
          ref={menuRef}
          role="menu"
          aria-label="Conversation branches"
          onKeyDown={onKeyDown}
          onBlur={onBlur}
          className="menu left-0 top-full mt-1 w-64 p-1"
        >
          <div className="px-2.5 pb-1 pt-1.5 text-2xs font-medium text-subtle">Conversation branches</div>
          {branches.map((b, i) => (
            <button
              key={b.branch_id}
              type="button"
              role="menuitemradio"
              aria-checked={b.is_active}
              className="menu-item"
              onClick={() => {
                close();
                triggerRef.current?.focus({ preventScroll: true });
                if (!b.is_active) void pick(b.branch_id);
              }}
            >
              <GitBranch className="h-3.5 w-3.5 text-subtle" />
              <span className="flex-1">
                Branch {i + 1}
                <span className="ml-1.5 font-mono text-2xs text-subtle">{short(b.branch_id, 6)}</span>
              </span>
              <span className="text-2xs text-subtle">{b.node_count} msgs</span>
              {b.is_active && <Check className="h-3.5 w-3.5 text-accent" />}
            </button>
          ))}
        </div>
      )}
    </div>
  );
}

// ------------------------------------------------------------------ user / workspace menu

function CapList({ icon: Icon, label, items }: { icon: typeof Layers; label: string; items: { name: string; hint?: string }[] }) {
  return (
    <div className="px-3 py-2">
      <div className="mb-1.5 flex items-center gap-1.5 text-xs font-medium text-subtle">
        <Icon className="h-3 w-3" /> {label}
        <span className="ml-auto">{items.length}</span>
      </div>
      {items.length ? (
        <div className="flex flex-wrap gap-1">
          {items.map((i) => (
            <span key={i.name} className="chip" title={i.hint}>
              {i.name}
            </span>
          ))}
        </div>
      ) : (
        <div className="text-xs text-subtle">Not granted</div>
      )}
    </div>
  );
}

function UserMenu() {
  const me = useStore((s) => s.me);
  const theme = useStore((s) => s.theme);
  const [open, setOpen] = useState(false);
  const [devOpen, setDevOpen] = useState(false);
  const [shortcutsOpen, setShortcutsOpen] = useState(false);
  const ref = useRef<HTMLDivElement>(null);
  const menuRef = useRef<HTMLDivElement>(null);
  const triggerRef = useRef<HTMLButtonElement>(null);
  const close = useCallback(() => {
    setOpen(false);
    setDevOpen(false);
    setShortcutsOpen(false);
  }, []);
  useClickOutside(ref, close, open);
  const { onKeyDown, onBlur } = useMenuKeyboard(menuRef, triggerRef, open, close);
  const shortcuts = useMemo(
    () => [
      { label: "Search conversations", keys: shortcutLabel("K") },
      { label: "New conversation", keys: shortcutLabel("O", { shift: true }) },
      { label: "Toggle sidebar", keys: `${shortcutLabel("\\")} / ${shortcutLabel("B")}` },
      { label: "Stop generating", keys: shortcutLabel(".") },
      { label: "Approve / submit", keys: modEnterLabel() },
    ],
    [],
  );
  if (!me) return <div className="h-8 w-8 animate-pulse rounded-full bg-hover" />;
  const caps = me.capabilities;
  const token = getToken();

  return (
    <div ref={ref} className="relative">
      <button
        ref={triggerRef}
        type="button"
        onClick={() => setOpen((o) => !o)}
        className="flex items-center gap-2 rounded-full py-1 pl-1 pr-2 transition-colors hover:bg-hover"
        aria-haspopup="menu"
        aria-expanded={open}
      >
        <span className="flex h-7 w-7 items-center justify-center rounded-full border border-line/80 bg-fg/[0.07] text-2xs font-medium text-fg">
          {initials(me.display_name)}
        </span>
        <span className="hidden text-sm font-medium text-fg md:inline">{me.display_name}</span>
        <ChevronDown className="hidden h-3.5 w-3.5 text-subtle md:block" />
      </button>

      {open && (
        <div
          ref={menuRef}
          className="menu right-0 top-full mt-1.5 w-[320px] overflow-hidden"
          role="menu"
          aria-label="Workspace menu"
          onKeyDown={onKeyDown}
          onBlur={onBlur}
        >
          <div className="flex items-center gap-3 border-b border-line px-3 py-3">
            <span className="flex h-10 w-10 items-center justify-center rounded-full border border-line/80 bg-fg/[0.07] text-sm font-medium text-fg">
              {initials(me.display_name)}
            </span>
            <div className="min-w-0">
              <div className="truncate text-ui font-semibold text-fg">{me.display_name}</div>
              <div className="truncate text-xs text-subtle">
                {me.department ?? "No department"} · {me.persona_title}
              </div>
              <div className="truncate font-mono text-2xs text-subtle">{me.user_id}</div>
            </div>
          </div>

          <div className="max-h-[46vh] overflow-y-auto border-b border-line py-1">
            <CapList
              icon={Layers}
              label="Domain agents"
              items={caps.domain_agents.map((a) => ({ name: a.name, hint: a.description }))}
            />
            <CapList icon={BookOpen} label="Skills" items={caps.skills.map((s) => ({ name: s }))} />
            <CapList icon={Plug} label="MCP tools" items={caps.mcp_tools.map((s) => ({ name: s }))} />
            {me.roles.length > 0 && (
              <div className="px-3 pb-2 pt-1 text-2xs text-subtle">Roles: {me.roles.join(", ")}</div>
            )}
          </div>

          <div className="p-1">
            <button type="button" role="menuitem" className="menu-item" onClick={toggleTheme}>
              {theme === "dark" ? <Sun className="h-4 w-4 text-subtle" /> : <Moon className="h-4 w-4 text-subtle" />}
              {theme === "dark" ? "Light mode" : "Dark mode"}
            </button>
            <button
              type="button"
              role="menuitem"
              className="menu-item"
              onClick={() => setShortcutsOpen((o) => !o)}
              aria-expanded={shortcutsOpen}
            >
              <Keyboard className="h-4 w-4 text-subtle" />
              <span className="flex-1">Keyboard shortcuts</span>
              <ChevronRight className={clsx("h-3.5 w-3.5 text-subtle transition-transform", shortcutsOpen && "rotate-90")} />
            </button>
            {shortcutsOpen && (
              <div className="ml-6 space-y-1 border-l border-line py-1 pl-2.5 pr-2">
                {shortcuts.map((sc) => (
                  <div key={sc.label} className="flex items-center justify-between gap-2 py-0.5 text-xs">
                    <span className="text-muted">{sc.label}</span>
                    <kbd className="kbd shrink-0 font-sans">{sc.keys}</kbd>
                  </div>
                ))}
              </div>
            )}
            {devIdentitiesEnabled && (
              <>
                <button
                  type="button"
                  role="menuitem"
                  className="menu-item"
                  onClick={() => setDevOpen((o) => !o)}
                  aria-expanded={devOpen}
                >
                  <UserRoundCog className="h-4 w-4 text-subtle" />
                  <span className="flex-1">Switch dev identity</span>
                  <span className="badge badge-warn px-1.5">DEV</span>
                  <ChevronRight className={clsx("h-3.5 w-3.5 text-subtle transition-transform", devOpen && "rotate-90")} />
                </button>
                {devOpen && (
                  <div className="ml-6 border-l border-line pl-1">
                    {DEV_IDENTITIES.map((d) => (
                      <button
                        key={d.token}
                        type="button"
                        role="menuitem"
                        className="menu-item"
                        onClick={() => {
                          close();
                          triggerRef.current?.focus({ preventScroll: true });
                          if (d.token !== token) void switchIdentity(d.token);
                        }}
                      >
                        <LogIn className="h-3.5 w-3.5 text-subtle" />
                        <span className="flex-1">
                          <span className="block text-sm">{d.name}</span>
                          <span className="block text-2xs text-subtle">
                            {d.department} · {d.title}
                          </span>
                        </span>
                        {d.token === token && <Check className="h-3.5 w-3.5 text-accent" />}
                      </button>
                    ))}
                    <div className="px-2.5 pb-1.5 pt-0.5 text-2xs text-subtle">Local / POC only — production uses SSO.</div>
                  </div>
                )}
              </>
            )}
          </div>
        </div>
      )}
    </div>
  );
}

// ------------------------------------------------------------------ bar

export function TopBar() {
  const sidebarOpen = useStore((s) => s.sidebarOpen);
  const artifactsOpen = useStore((s) => s.artifactsOpen);
  const theme = useStore((s) => s.theme);
  const session = useActiveSession();
  const busy = isBusy(session);
  const sidebarKey = useMemo(() => shortcutLabel("\\"), []);

  return (
    <header className="relative flex h-14 shrink-0 items-center gap-2 border-b border-line/40 px-3 sm:gap-3 sm:px-4">
      {!sidebarOpen && (
        <Tip label={`Open sidebar (${sidebarKey})`}>
          <button
            type="button"
            className="icon-btn"
            onClick={toggleSidebar}
            aria-label="Open sidebar"
            aria-keyshortcuts="Meta+\ Control+\ Meta+B Control+B"
            data-sidebar-open
          >
            <PanelLeftOpen className="h-4 w-4" />
          </button>
        </Tip>
      )}
      <div className="flex min-w-0 flex-1 items-center gap-2">
        <h1 className="min-w-[4rem] truncate text-ui font-semibold tracking-[-0.01em] text-fg">{session?.title ?? "New conversation"}</h1>
        {busy && (
          <span className="badge badge-accent">
            <span className="h-1.5 w-1.5 animate-pulseDot rounded-full bg-accent" aria-hidden />
            <span className="sr-only sm:not-sr-only">Working</span>
          </span>
        )}
        {session?.status === "waiting_hitl" && (
          <span className="badge badge-warn">
            <span className="h-1.5 w-1.5 rounded-full bg-warn sm:hidden" aria-hidden />
            <span className="sr-only sm:not-sr-only">Needs input</span>
          </span>
        )}
        <BranchSelect />
      </div>

      <div className="ml-auto flex shrink-0 items-center gap-1 sm:gap-1.5">
        <ConnectionIndicator />
        <ModelBadge />
        {session && (
          <Tip label="Workspace files & artifacts">
            <button
              type="button"
              className={clsx("icon-btn", artifactsOpen && "bg-hover text-fg")}
              onClick={() => setState({ artifactsOpen: !artifactsOpen })}
              aria-label="Toggle artifacts"
            >
              <FolderOpen className="h-4 w-4" />
            </button>
          </Tip>
        )}
        {/* Theme toggle also lives in the user menu; hide the duplicate on phones to save width. */}
        <span className="hidden sm:inline-flex">
          <Tip label={theme === "dark" ? "Light mode" : "Dark mode"}>
            <button type="button" className="icon-btn" onClick={toggleTheme} aria-label="Toggle theme">
              {theme === "dark" ? <Sun className="h-4 w-4" /> : <Moon className="h-4 w-4" />}
            </button>
          </Tip>
        </span>
        <UserMenu />
      </div>
      {busy && <div className="progress-hairline pointer-events-none absolute inset-x-0 bottom-0" aria-hidden />}
    </header>
  );
}
