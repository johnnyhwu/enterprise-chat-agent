// Keyboard helpers shared by every text input that submits on Enter.
//
// CJK IMEs (Zhuyin/注音, Cangjie/倉頡, Pinyin/拼音, Japanese kana…) use Enter to confirm a
// candidate. Browsers disagree on how that keydown is reported:
//   * Chrome / Firefox: `isComposing === true` on the confirming keydown;
//   * Safari (macOS / iOS): the keydown fires *after* `compositionend`, so
//     `isComposing === false`, but `keyCode === 229` ("Process" key).
// Checking all three signals makes "pick a candidate" never submit the message.

/** Minimal shape of a React or DOM keyboard event (keeps the helpers easy to unit test). */
export interface KeyLike {
  key: string;
  shiftKey?: boolean;
  metaKey?: boolean;
  ctrlKey?: boolean;
  altKey?: boolean;
  keyCode?: number;
  isComposing?: boolean;
  nativeEvent?: { isComposing?: boolean; keyCode?: number };
}

/** True while (or right as) an IME composition is being confirmed. */
export function isImeComposing(e: KeyLike): boolean {
  return Boolean(
    e.isComposing ||
      e.nativeEvent?.isComposing ||
      e.keyCode === 229 ||
      e.nativeEvent?.keyCode === 229 ||
      e.key === "Process",
  );
}

/** Plain Enter (no Shift) that is not confirming an IME candidate. */
export function isSubmitEnter(e: KeyLike): boolean {
  return e.key === "Enter" && !e.shiftKey && !isImeComposing(e);
}

/** ⌘/Ctrl + Enter that is not confirming an IME candidate. */
export function isModEnter(e: KeyLike): boolean {
  return e.key === "Enter" && Boolean(e.metaKey || e.ctrlKey) && !isImeComposing(e);
}

/** Escape that does not merely dismiss an IME candidate window. */
export function isPlainEscape(e: KeyLike): boolean {
  return e.key === "Escape" && !isImeComposing(e);
}

/** Next index for roving focus in a vertical menu (wraps around). Returns -1 for other keys. */
export function nextRovingIndex(current: number, length: number, key: string): number {
  if (length <= 0) return -1;
  switch (key) {
    case "ArrowDown":
      return current < 0 ? 0 : (current + 1) % length;
    case "ArrowUp":
      return current < 0 ? length - 1 : (current - 1 + length) % length;
    case "Home":
      return 0;
    case "End":
      return length - 1;
    default:
      return -1;
  }
}

/** Shortcut label for the platform (⌘↵ on Apple, Ctrl+↵ elsewhere). */
export function modEnterLabel(): string {
  const p = typeof navigator !== "undefined" ? `${navigator.platform ?? ""} ${navigator.userAgent ?? ""}` : "";
  return /Mac|iPhone|iPad|iPod/i.test(p) || !p ? "⌘↵" : "Ctrl+↵";
}

/** True on macOS / iOS (or when the platform can't be detected, e.g. SSR/tests). */
export function isApplePlatform(): boolean {
  const p = typeof navigator !== "undefined" ? `${navigator.platform ?? ""} ${navigator.userAgent ?? ""}` : "";
  return /Mac|iPhone|iPad|iPod/i.test(p) || !p.trim();
}

/**
 * Platform-specific label for a Mod-based shortcut:
 * `shortcutLabel("K")` → "⌘K" / "Ctrl K"; `shortcutLabel("O", { shift: true })` → "⌘⇧O" / "Ctrl Shift O".
 */
export function shortcutLabel(key: string, opts: { shift?: boolean; apple?: boolean } = {}): string {
  const apple = opts.apple ?? isApplePlatform();
  const k = key.toUpperCase();
  return apple ? `⌘${opts.shift ? "⇧" : ""}${k}` : `Ctrl ${opts.shift ? "Shift " : ""}${k}`;
}

export type GlobalShortcut = "new_chat" | "toggle_sidebar" | "search" | "stop";

/** Match app-wide Mod shortcuts (⌘/Ctrl + ⇧O, \, B, K, .). Returns null if not a global shortcut. */
export function matchGlobalShortcut(e: KeyLike): GlobalShortcut | null {
  if (!(e.metaKey || e.ctrlKey) || e.altKey || isImeComposing(e)) return null;
  const k = e.key.toLowerCase();
  if (e.shiftKey) {
    return k === "o" ? "new_chat" : null;
  }
  if (k === "\\" || k === "b") return "toggle_sidebar";
  if (k === "k") return "search";
  if (k === ".") return "stop";
  return null;
}
