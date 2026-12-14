// Compact Turn Options bar in the composer footer: Mode/Style, Sources and Plan Mode.
// Everything here only narrows what AAA already grants — the server re-checks it all.

import { forwardRef, useCallback, useRef, useState, type FocusEvent, type KeyboardEvent, type ReactNode } from "react";
import clsx from "clsx";
import {
  AlignLeft,
  Briefcase,
  Check,
  ChevronDown,
  Layers,
  Library,
  MessageSquare,
  Minimize2,
  ShieldCheck,
  SlidersHorizontal,
  Timer,
} from "lucide-react";
import type { ResponseStyle, TurnMode } from "@/api/types";
import { useClickOutside, useMenuKeyboard } from "@/lib/hooks";
import { RESPONSE_STYLES, TKMS_SPACES, TURN_MODES, activeSourceCount, allTkmsSpacesSelected } from "@/lib/turnOptions";
import { useStore } from "@/store/store";
import { toggleDomainAgent, toggleTkmsSpace, updateTurnOptions } from "@/store/actions";

const MODE_ICON: Record<TurnMode, typeof SlidersHorizontal> = {
  standard: SlidersHorizontal,
  fast: Timer,
  deep: Layers,
  chat_only: MessageSquare,
};

const STYLE_ICON: Record<ResponseStyle, typeof AlignLeft> = {
  default: AlignLeft,
  concise: Minimize2,
  executive: Briefcase,
};

const pill = (active: boolean, open = false) =>
  clsx(
    "inline-flex h-8 shrink-0 items-center gap-1.5 rounded-lg border px-2 text-sm font-medium transition-colors select-none",
    active
      ? "border-accent/25 bg-accent/[0.08] text-accent hover:bg-accent/[0.13]"
      : clsx("border-transparent text-subtle hover:bg-hover/70 hover:text-fg", open && "bg-hover text-fg"),
  );

// ------------------------------------------------------------------ primitives

function usePopover() {
  const [open, setOpen] = useState(false);
  const ref = useRef<HTMLDivElement>(null);
  const menuRef = useRef<HTMLDivElement>(null);
  const triggerRef = useRef<HTMLButtonElement>(null);
  const close = useCallback(() => setOpen(false), []);
  useClickOutside(ref, close, open);
  const keys = useMenuKeyboard(menuRef, triggerRef, open, close);
  const closeAndRefocus = useCallback(() => {
    setOpen(false);
    triggerRef.current?.focus({ preventScroll: true });
  }, []);
  return { open, setOpen, ref, menuRef, triggerRef, close: closeAndRefocus, keys };
}

interface PopoverProps {
  children: ReactNode;
  className?: string;
  label: string;
  onKeyDown: (e: KeyboardEvent<HTMLElement>) => void;
  onBlur: (e: FocusEvent<HTMLElement>) => void;
}

/** `role="menu"` popover: children are menuitemradio / menuitemcheckbox rows. */
const Popover = forwardRef<HTMLDivElement, PopoverProps>(function Popover({ children, className, label, onKeyDown, onBlur }, ref) {
  return (
    <div
      ref={ref}
      role="menu"
      aria-label={label}
      onKeyDown={onKeyDown}
      onBlur={onBlur}
      className={clsx("menu bottom-full left-0 mb-2 max-h-[min(70vh,520px)] max-w-[calc(100vw-2rem)] overflow-y-auto p-1", className)}
    >
      {children}
    </div>
  );
});

function SectionLabel({ children, action }: { children: ReactNode; action?: ReactNode }) {
  return (
    <div className="flex items-center justify-between px-2.5 pb-1 pt-2 text-2xs font-medium uppercase tracking-wide text-subtle">
      <span>{children}</span>
      {action}
    </div>
  );
}

function CheckBox({ checked }: { checked: boolean }) {
  return (
    <span
      aria-hidden
      className={clsx(
        "flex h-4 w-4 shrink-0 items-center justify-center rounded-[5px] border transition-colors",
        checked ? "border-accent bg-accent text-white" : "border-line bg-bg",
      )}
    >
      {checked && <Check className="h-3 w-3" strokeWidth={3} />}
    </span>
  );
}

function CheckRow({ checked, onToggle, label, hint, icon }: { checked: boolean; onToggle: () => void; label: string; hint?: string; icon?: ReactNode }) {
  return (
    <button type="button" role="menuitemcheckbox" aria-checked={checked} onClick={onToggle} className="menu-item items-start py-2" title={hint}>
      <span className="mt-0.5">
        <CheckBox checked={checked} />
      </span>
      <span className="min-w-0 flex-1">
        <span className="flex items-center gap-1.5">
          {icon}
          <span className="truncate">{label}</span>
        </span>
        {hint && <span className="mt-0.5 block truncate text-xs text-subtle">{hint}</span>}
      </span>
    </button>
  );
}

// ------------------------------------------------------------------ mode + style

function ModePicker() {
  const { mode, responseStyle } = useStore((s) => s.turnOptions);
  const { open, setOpen, ref, menuRef, triggerRef, close, keys } = usePopover();
  const current = TURN_MODES.find((m) => m.id === mode) ?? TURN_MODES[0];
  const Icon = MODE_ICON[current.id];
  const styleLabel = RESPONSE_STYLES.find((s) => s.id === responseStyle)?.label;
  const nonDefault = mode !== "standard" || responseStyle !== "default";
  return (
    <div ref={ref} className="relative">
      <button
        ref={triggerRef}
        type="button"
        aria-haspopup="menu"
        aria-expanded={open}
        onClick={() => setOpen((o) => !o)}
        className={pill(nonDefault, open)}
        title={`${current.label} — ${current.hint}`}
      >
        <Icon className="h-3.5 w-3.5" />
        <span className="hidden sm:inline">{current.label}</span>
        {responseStyle !== "default" && <span className="hidden text-xs opacity-75 md:inline">· {styleLabel}</span>}
        <ChevronDown className="h-3 w-3 opacity-60" />
      </button>
      {open && (
        <Popover ref={menuRef} label="Mode and response style" className="w-72" {...keys}>
          <SectionLabel>Mode</SectionLabel>
          {TURN_MODES.map((m) => {
            const MIcon = MODE_ICON[m.id];
            const selected = m.id === mode;
            return (
              <button
                key={m.id}
                type="button"
                role="menuitemradio"
                aria-checked={selected}
                onClick={() => updateTurnOptions({ mode: m.id })}
                className="menu-item py-2"
              >
                <MIcon className={clsx("h-4 w-4 shrink-0", selected ? "text-accent" : "text-subtle")} />
                <span className="min-w-0 flex-1">
                  <span className="block font-medium">{m.label}</span>
                  <span className="block truncate text-xs text-subtle">{m.hint}</span>
                </span>
                {selected && <Check className="h-4 w-4 shrink-0 text-accent" />}
              </button>
            );
          })}
          <div className="mx-2 my-1 border-t border-line/70" />
          <SectionLabel>Response style</SectionLabel>
          <div className="grid grid-cols-3 gap-1 px-1.5 pb-1.5" role="group" aria-label="Response style">
            {RESPONSE_STYLES.map((st) => {
              const SIcon = STYLE_ICON[st.id];
              const selected = st.id === responseStyle;
              return (
                <button
                  key={st.id}
                  type="button"
                  role="menuitemradio"
                  aria-checked={selected}
                  title={st.hint}
                  onClick={() => updateTurnOptions({ responseStyle: st.id })}
                  className={clsx(
                    "flex flex-col items-center gap-1 rounded-lg border px-1 py-2 text-xs font-medium transition-colors",
                    selected ? "border-accent/40 bg-accent/10 text-accent" : "border-line text-muted hover:bg-hover hover:text-fg",
                  )}
                >
                  <SIcon className="h-3.5 w-3.5" />
                  {st.label}
                </button>
              );
            })}
          </div>
          <div className="px-2.5 pb-1.5 text-2xs text-subtle">{RESPONSE_STYLES.find((s) => s.id === responseStyle)?.hint}</div>
          <div className="flex justify-end px-1.5 pb-1">
            <button type="button" className="btn btn-ghost h-7 px-2 text-xs" onClick={close}>
              Done
            </button>
          </div>
        </Popover>
      )}
    </div>
  );
}

// ------------------------------------------------------------------ sources

function SourcesPicker() {
  const opts = useStore((s) => s.turnOptions);
  const agents = useStore((s) => s.me?.capabilities.domain_agents ?? null) ?? [];
  const { open, setOpen, ref, menuRef, triggerRef, keys } = usePopover();
  const count = activeSourceCount(opts, agents);
  const total = TKMS_SPACES.length + agents.length;
  const chatOnly = opts.mode === "chat_only";
  const allSpaces = allTkmsSpacesSelected(opts.tkmsSpaces);
  const disabled = new Set(opts.disabledAgents);
  const narrowed = count < total;
  return (
    <div ref={ref} className="relative">
      <button
        ref={triggerRef}
        type="button"
        aria-haspopup="menu"
        aria-expanded={open}
        onClick={() => setOpen((o) => !o)}
        className={clsx(pill(narrowed && !chatOnly, open), chatOnly && "opacity-60")}
        title={chatOnly ? "Sources are not used in Chat only mode" : `${count} of ${total} sources active`}
      >
        <Library className="h-3.5 w-3.5" />
        <span className="hidden sm:inline">Sources</span>
        {(narrowed || chatOnly) && (
          <span className="text-2xs tabular-nums opacity-85">
            {chatOnly ? "off" : `${count}/${total}`}
          </span>
        )}
      </button>
      {open && (
        <Popover ref={menuRef} label="Sources" className="w-80" {...keys}>
          {chatOnly && (
            <div className="mx-1.5 mb-1 mt-1.5 rounded-lg bg-warn/[0.1] px-2.5 py-1.5 text-xs text-warn">
              Chat only mode skips knowledge search and agents. Your selection applies when you switch back.
            </div>
          )}
          <SectionLabel
            action={
              <button
                type="button"
                onClick={() => updateTurnOptions({ tkmsSpaces: allSpaces ? [] : TKMS_SPACES.map((s) => s.id) })}
                className="rounded px-1 normal-case tracking-normal text-accent hover:underline"
              >
                {allSpaces ? "None" : "All"}
              </button>
            }
          >
            Knowledge spaces
          </SectionLabel>
          {TKMS_SPACES.map((sp) => (
            <CheckRow
              key={sp.id}
              checked={opts.tkmsSpaces.includes(sp.id)}
              onToggle={() => toggleTkmsSpace(sp.id)}
              label={sp.label}
              hint={sp.hint}
            />
          ))}
          {opts.tkmsSpaces.length === 0 && (
            <div className="px-2.5 pb-1 text-xs text-subtle">Knowledge search is off for new messages.</div>
          )}
          <div className="mx-2 my-1 border-t border-line/70" />
          <SectionLabel action={<span className="normal-case tracking-normal">{agents.length - agents.filter((a) => disabled.has(a.name)).length}/{agents.length}</span>}>
            Domain agents
          </SectionLabel>
          {agents.length ? (
            agents.map((a) => (
              <CheckRow
                key={a.name}
                checked={!disabled.has(a.name)}
                onToggle={() => toggleDomainAgent(a.name)}
                label={a.name}
                hint={a.description}
                icon={<Layers className="h-3.5 w-3.5 shrink-0 text-subtle" />}
              />
            ))
          ) : (
            <div className="px-2.5 pb-2 text-xs text-subtle">No domain agents are granted to your workspace.</div>
          )}
          {narrowed && (
            <>
              <div className="mx-2 my-1 border-t border-line/70" />
              <div className="flex items-center justify-between px-2.5 pb-1 text-xs text-subtle">
                <span className="tabular-nums">
                  {count} of {total} sources active
                </span>
                <button
                  type="button"
                  onClick={() => updateTurnOptions({ tkmsSpaces: TKMS_SPACES.map((s) => s.id), disabledAgents: [] })}
                  className="btn btn-ghost h-6 px-2 text-xs"
                >
                  Reset
                </button>
              </div>
            </>
          )}
        </Popover>
      )}
    </div>
  );
}

// ------------------------------------------------------------------ plan mode

function PlanModeToggle() {
  const on = useStore((s) => s.turnOptions.requireExecApproval);
  return (
    <button
      type="button"
      aria-pressed={on}
      onClick={() => updateTurnOptions({ requireExecApproval: !on })}
      className={pill(on)}
      title={on ? "Plan mode on: the agent asks before running code" : "Ask for approval before the agent runs code"}
    >
      <ShieldCheck className="h-3.5 w-3.5" />
      <span className="hidden sm:inline">Ask before code</span>
    </button>
  );
}

/** Applies to the next new turn or edit (queued follow-ups join the running turn's plan). */
export function TurnOptionsBar() {
  return (
    <div role="group" className="flex min-w-0 items-center gap-0.5" aria-label="Turn options">
      <ModePicker />
      <SourcesPicker />
      <PlanModeToggle />
    </div>
  );
}
