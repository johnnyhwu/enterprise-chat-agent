import { useCallback, useEffect, useRef, useState, type FocusEvent, type KeyboardEvent as ReactKeyboardEvent, type RefObject } from "react";
import { nextRovingIndex } from "./keys";
import { toast } from "@/store/store";

/**
 * Should a document-level Escape close the popover rooted at `root`? Only when focus is
 * inside it or nowhere in particular — an Escape meant for the message edit box or the
 * HITL textarea must not also close an unrelated popover.
 */
export function escapeTargetsPopover(root: HTMLElement | null, active: Element | null, body: Element | null): boolean {
  if (!root) return false;
  if (!active || active === body) return true;
  return root.contains(active);
}

export function useClickOutside(ref: RefObject<HTMLElement | null>, onOutside: () => void, active = true): void {
  useEffect(() => {
    if (!active) return;
    const onDown = (e: MouseEvent) => {
      if (ref.current && !ref.current.contains(e.target as Node)) onOutside();
    };
    const onKey = (e: KeyboardEvent) => {
      if (e.key !== "Escape" || e.defaultPrevented) return;
      if (escapeTargetsPopover(ref.current, document.activeElement, document.body)) {
        // Claim the key so the shared overlay stack (window listener) doesn't also close
        // the drawer / canvas underneath this popover.
        e.preventDefault();
        onOutside();
      }
    };
    document.addEventListener("mousedown", onDown);
    document.addEventListener("keydown", onKey);
    return () => {
      document.removeEventListener("mousedown", onDown);
      document.removeEventListener("keydown", onKey);
    };
  }, [ref, onOutside, active]);
}

const MENU_ITEMS = '[role="menuitem"]:not([disabled]),[role="menuitemradio"]:not([disabled]),[role="menuitemcheckbox"]:not([disabled])';

/**
 * Keyboard behaviour for a `role="menu"` popover: focuses the checked (or first) item on
 * open, ArrowUp/ArrowDown/Home/End roving focus, Escape closes and returns focus to the
 * trigger (without leaking to other Escape handlers), Tab / focus leaving closes it.
 */
export function useMenuKeyboard(
  menuRef: RefObject<HTMLElement | null>,
  triggerRef: RefObject<HTMLElement | null>,
  open: boolean,
  close: () => void,
) {
  useEffect(() => {
    if (!open) return;
    const id = requestAnimationFrame(() => {
      const menu = menuRef.current;
      if (!menu) return;
      const target =
        menu.querySelector<HTMLElement>('[aria-checked="true"]:not([disabled])') ?? menu.querySelector<HTMLElement>(MENU_ITEMS);
      target?.focus({ preventScroll: true });
    });
    return () => cancelAnimationFrame(id);
  }, [open, menuRef]);

  const onKeyDown = (e: ReactKeyboardEvent<HTMLElement>) => {
    const menu = menuRef.current;
    if (!menu) return;
    if (e.key === "Escape") {
      e.preventDefault();
      e.stopPropagation();
      close();
      triggerRef.current?.focus({ preventScroll: true });
      return;
    }
    if (e.key === "Tab") {
      close();
      return;
    }
    const items = [...menu.querySelectorAll<HTMLElement>(MENU_ITEMS)];
    const next = nextRovingIndex(items.indexOf(document.activeElement as HTMLElement), items.length, e.key);
    if (next >= 0) {
      e.preventDefault();
      items[next].focus({ preventScroll: true });
    }
  };

  const onBlur = (e: FocusEvent<HTMLElement>) => {
    const to = e.relatedTarget as Node | null;
    const root = menuRef.current?.parentElement ?? menuRef.current;
    if (to && root && !root.contains(to)) close();
  };

  return { onKeyDown, onBlur };
}

export function useElementWidth<T extends HTMLElement>(): [RefObject<T>, number] {
  const ref = useRef<T>(null);
  const [width, setWidth] = useState(0);
  useEffect(() => {
    const el = ref.current;
    if (!el) return;
    const cs = window.getComputedStyle(el);
    const padX = (parseFloat(cs.paddingLeft) || 0) + (parseFloat(cs.paddingRight) || 0);
    setWidth(Math.max(0, Math.round(el.clientWidth - padX)));
    const ro = new ResizeObserver(([entry]) => setWidth(Math.round(entry.contentRect.width)));
    ro.observe(el);
    return () => ro.disconnect();
  }, []);
  return [ref, width];
}

/** Re-render every `ms` (relative timestamps). */
export function useTick(ms = 30_000): number {
  const [n, setN] = useState(0);
  useEffect(() => {
    const t = setInterval(() => setN((x) => x + 1), ms);
    return () => clearInterval(t);
  }, [ms]);
  return n;
}

export const COPY_FEEDBACK_MS = 1400;

export interface CopyFeedback {
  copy: (text: string) => Promise<boolean>;
  dispose: () => void;
}

/**
 * Framework-free copy feedback state machine behind `useCopy`:
 * - `onCopied(true)` only after the clipboard write actually succeeded;
 * - a rapid second click restarts the reset timer instead of racing the first one;
 * - failures call `onError` (and never flip `copied`).
 */
export function createCopyFeedback(opts: {
  onCopied: (v: boolean) => void;
  onError?: (e: unknown) => void;
  write?: (text: string) => Promise<void>;
  ms?: number;
}): CopyFeedback {
  const write = opts.write ?? copyText;
  const ms = opts.ms ?? COPY_FEEDBACK_MS;
  let timer: ReturnType<typeof setTimeout> | null = null;
  let disposed = false;
  const clear = () => {
    if (timer) clearTimeout(timer);
    timer = null;
  };
  return {
    async copy(text) {
      try {
        await write(text);
      } catch (e) {
        if (!disposed) opts.onError?.(e);
        return false;
      }
      if (disposed) return true;
      clear();
      opts.onCopied(true);
      timer = setTimeout(() => {
        timer = null;
        opts.onCopied(false);
      }, ms);
      return true;
    },
    dispose() {
      disposed = true;
      clear();
    },
  };
}

export function useCopy(): [boolean, (text: string) => void] {
  const [copied, setCopied] = useState(false);
  const ctl = useRef<CopyFeedback | null>(null);
  if (!ctl.current) {
    ctl.current = createCopyFeedback({
      onCopied: setCopied,
      onError: () => toast("Couldn't copy to clipboard", "error"),
    });
  }
  useEffect(() => () => ctl.current?.dispose(), []);
  const copy = useCallback((text: string) => void ctl.current?.copy(text), []);
  return [copied, copy];
}

/** Copy to clipboard; rejects when both the async Clipboard API and the legacy fallback fail. */
export async function copyText(text: string): Promise<void> {
  try {
    await navigator.clipboard.writeText(text);
  } catch {
    const ta = document.createElement("textarea");
    ta.value = text;
    ta.style.position = "fixed";
    ta.style.opacity = "0";
    document.body.appendChild(ta);
    ta.select();
    let ok = false;
    try {
      ok = document.execCommand("copy");
    } finally {
      ta.remove();
    }
    if (!ok) throw new Error("copy failed");
  }
}

/** Live `matchMedia` result (false during SSR / tests without matchMedia). */
export function useMediaQuery(query: string): boolean {
  const get = () => typeof window !== "undefined" && typeof window.matchMedia === "function" && window.matchMedia(query).matches;
  const [match, setMatch] = useState(get);
  useEffect(() => {
    if (typeof window === "undefined" || typeof window.matchMedia !== "function") return;
    const mql = window.matchMedia(query);
    const on = () => setMatch(mql.matches);
    on();
    mql.addEventListener("change", on);
    return () => mql.removeEventListener("change", on);
  }, [query]);
  return match;
}

/** Show a loading state only after `ms` (avoids a skeleton flash on fast loads). */
export function useDelayedFlag(active: boolean, ms = 150): boolean {
  const [on, setOn] = useState(false);
  useEffect(() => {
    if (!active) {
      setOn(false);
      return;
    }
    const t = setTimeout(() => setOn(true), ms);
    return () => clearTimeout(t);
  }, [active, ms]);
  return on;
}
