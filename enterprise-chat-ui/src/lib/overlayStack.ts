// One shared stack for dismissible overlays (lightbox, canvas modal, artifacts drawer,
// narrow sidebar). A single window-level Escape listener closes only the topmost overlay,
// so one keypress never collapses several layers at once.
//
// Ordering is LIFO by open time: a lightbox opened from the drawer closes before the
// drawer, the drawer before the sidebar, and so on.
//
// Listener placement: `window` (bubble). Inputs, menus and popovers that handle Escape
// themselves call `preventDefault()` / `stopPropagation()` first; the stack ignores those
// events, so e.g. Escape in the message edit box never also closes the drawer.

import { useEffect, useRef, type RefObject } from "react";
import { isPlainEscape, type KeyLike } from "./keys";

export interface OverlayOptions {
  /**
   * Non-modal overlays (e.g. the docked drawer at ≥xl) only claim Escape when focus is
   * inside them (or nowhere in particular). Otherwise Escape falls through to the next
   * overlay below. Returning `undefined` means "not scoped right now" (modal mode), which
   * lets one registration switch between modal and docked without re-registering.
   */
  scope?: () => HTMLElement | null | undefined;
  /** Element to refocus when this overlay is removed. */
  restoreFocus?: HTMLElement | null;
}

interface Entry extends OverlayOptions {
  id: number;
  close: () => void;
}

const stack: Entry[] = [];
let seq = 0;
let installed = false;

function install(): void {
  if (installed || typeof window === "undefined") return;
  installed = true;
  window.addEventListener("keydown", (e) => {
    handleOverlayEscape(e);
  });
}

export type OverlayHandle = (() => void) & { isTop: () => boolean };

/** Register an overlay; returns a function that removes it (idempotent) + `isTop()`. */
export function pushOverlay(close: () => void, opts: OverlayOptions = {}): OverlayHandle {
  install();
  const entry: Entry = { id: ++seq, close, ...opts };
  stack.push(entry);
  const remove = () => {
    const i = stack.findIndex((e) => e.id === entry.id);
    if (i < 0) return;
    stack.splice(i, 1);
    const el = entry.restoreFocus;
    if (el && typeof document !== "undefined" && document.contains(el)) el.focus({ preventScroll: true });
  };
  return Object.assign(remove, { isTop: () => stack[stack.length - 1]?.id === entry.id });
}

export const overlayCount = (): number => stack.length;

/** Test helper. */
export function resetOverlays(): void {
  stack.length = 0;
}

function claims(entry: Entry): boolean {
  if (!entry.scope || typeof document === "undefined") return true;
  const root = entry.scope();
  if (root === undefined) return true;
  const active = document.activeElement;
  if (!root) return false;
  return !active || active === document.body || root.contains(active);
}

type EscEvent = KeyLike & { defaultPrevented?: boolean; preventDefault?: () => void };

/** Close the topmost claiming overlay on a plain Escape. Returns true when one closed. */
export function handleOverlayEscape(e: EscEvent): boolean {
  if (!isPlainEscape(e) || e.defaultPrevented || !stack.length) return false;
  for (let i = stack.length - 1; i >= 0; i--) {
    const entry = stack[i];
    if (!claims(entry)) continue;
    e.preventDefault?.();
    entry.close();
    return true;
  }
  return false;
}

// ------------------------------------------------------------------ focus helpers

const FOCUSABLE =
  'a[href],button:not([disabled]),input:not([disabled]),select:not([disabled]),textarea:not([disabled]),[tabindex]:not([tabindex="-1"])';

function focusables(root: HTMLElement): HTMLElement[] {
  return [...root.querySelectorAll<HTMLElement>(FOCUSABLE)].filter((el) => !el.hasAttribute("inert") && el.offsetParent !== null);
}

export interface UseOverlayOptions {
  /** Container for the Tab focus trap (modal overlays). */
  trapRef?: RefObject<HTMLElement | null>;
  /** Trap focus inside `trapRef` (default true when a trapRef is given). */
  trap?: boolean;
  /** Element to focus when the overlay opens (defaults to the first focusable in trapRef). */
  initialFocusRef?: RefObject<HTMLElement | null>;
  /** Non-modal: only handle Escape while focus is inside this element. */
  scopeRef?: RefObject<HTMLElement | null>;
  /** Return focus to the element that was focused before opening (default true). */
  restoreFocus?: boolean;
}

/**
 * Register a dismissible overlay while `open`: Escape (topmost only), focus in/trap/restore.
 *
 * The overlay is registered exactly once per open. Mode options (`trap`, `trapRef`,
 * `scopeRef`) are read live through a ref, so e.g. the artifacts drawer crossing the
 * docked breakpoint keeps its stack position and never steals focus: initial focus runs
 * only on the closed → open edge and focus is restored only on a real close.
 */
export function useOverlay(open: boolean, onClose: () => void, opts: UseOverlayOptions = {}): void {
  const closeRef = useRef(onClose);
  closeRef.current = onClose;
  const optsRef = useRef(opts);
  optsRef.current = opts;

  useEffect(() => {
    if (!open) return;
    const isTrap = () => optsRef.current.trap ?? !!optsRef.current.trapRef;
    const prev = typeof document !== "undefined" ? (document.activeElement as HTMLElement | null) : null;
    const restore = optsRef.current.restoreFocus ?? true;
    const remove = pushOverlay(() => closeRef.current(), {
      scope: () => {
        const ref = optsRef.current.scopeRef;
        return ref ? ref.current : undefined;
      },
      restoreFocus: restore && prev && prev !== document.body ? prev : null,
    });
    let raf = 0;
    if (isTrap()) {
      raf = requestAnimationFrame(() => {
        const { trapRef, initialFocusRef } = optsRef.current;
        const root = trapRef?.current;
        const target = initialFocusRef?.current ?? (root ? focusables(root)[0] : null);
        if (root && !root.contains(document.activeElement)) target?.focus({ preventScroll: true });
      });
    }
    const onKey = (e: KeyboardEvent) => {
      // Only the topmost overlay traps Tab (a lightbox above the drawer owns focus).
      if (!isTrap() || e.key !== "Tab" || !remove.isTop()) return;
      const root = optsRef.current.trapRef?.current;
      if (!root) return;
      const items = focusables(root);
      if (!items.length) return;
      const first = items[0];
      const last = items[items.length - 1];
      const active = document.activeElement as HTMLElement | null;
      if (!root.contains(active)) {
        e.preventDefault();
        first.focus();
      } else if (e.shiftKey && active === first) {
        e.preventDefault();
        last.focus();
      } else if (!e.shiftKey && active === last) {
        e.preventDefault();
        first.focus();
      }
    };
    document.addEventListener("keydown", onKey);
    return () => {
      cancelAnimationFrame(raf);
      document.removeEventListener("keydown", onKey);
      remove();
    };
  }, [open]);
}
