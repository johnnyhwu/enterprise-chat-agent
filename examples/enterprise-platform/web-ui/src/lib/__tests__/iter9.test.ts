import { afterEach, describe, expect, it } from "vitest";
import { bucket, calendarDaysDiff } from "@/components/Sidebar";
import { scrollBehavior } from "@/lib/interaction";
import { isPlainEscape, isSubmitEnter, matchGlobalShortcut, nextRovingIndex, shortcutLabel } from "@/lib/keys";

// ============================================================================ 1. DST date bucketing

describe("Sidebar DST date bucketing", () => {
  const now = new Date(2026, 2, 15, 14, 30, 0); // 2026-03-15 14:30 local

  it("buckets null, Today, Yesterday, Previous 7 days, Previous 30 days, and Older accurately", () => {
    expect(bucket(null, now)).toBe("Older");
    expect(bucket(new Date(2026, 2, 15, 0, 5, 0).toISOString(), now)).toBe("Today");
    expect(bucket(new Date(2026, 2, 14, 23, 55, 0).toISOString(), now)).toBe("Yesterday");
    expect(bucket(new Date(2026, 2, 10, 12, 0, 0).toISOString(), now)).toBe("Previous 7 days");
    expect(bucket(new Date(2026, 1, 20, 12, 0, 0).toISOString(), now)).toBe("Previous 30 days");
    expect(bucket(new Date(2026, 0, 1, 12, 0, 0).toISOString(), now)).toBe("Older");
  });

  it("handles DST spring-forward (23h day) and fall-back (25h day) without mis-bucketing Yesterday", () => {
    const HOUR = 3_600_000;
    const base = Date.UTC(2026, 2, 8, 5, 0, 0);
    // 23 hours between local midnights on spring-forward day (0.9583 days -> rounds to 1, not floor 0)
    expect(calendarDaysDiff(base + 23 * HOUR, base)).toBe(1);
    // 25 hours between local midnights on fall-back day (1.0417 days -> rounds to 1)
    expect(calendarDaysDiff(base + 25 * HOUR, base)).toBe(1);
    // Same day (0 hours) -> 0
    expect(calendarDaysDiff(base, base)).toBe(0);
  });
});

// ============================================================================ 2. Reduced-motion scrollBehavior()

describe("scrollBehavior", () => {
  const origWindow = globalThis.window;

  afterEach(() => {
    if (origWindow === undefined) {
      delete (globalThis as { window?: unknown }).window;
    } else {
      Object.defineProperty(globalThis, "window", { value: origWindow, configurable: true, writable: true });
    }
  });

  it("returns smooth when window is undefined or reduced motion is not preferred", () => {
    delete (globalThis as { window?: unknown }).window;
    expect(scrollBehavior()).toBe("smooth");

    Object.defineProperty(globalThis, "window", {
      value: { matchMedia: () => ({ matches: false }) },
      configurable: true,
      writable: true,
    });
    expect(scrollBehavior()).toBe("smooth");
  });

  it("returns auto when prefers-reduced-motion: reduce matches", () => {
    Object.defineProperty(globalThis, "window", {
      value: {
        matchMedia: (q: string) => ({ matches: q === "(prefers-reduced-motion: reduce)" }),
      },
      configurable: true,
      writable: true,
    });
    expect(scrollBehavior()).toBe("auto");
  });
});

// ============================================================================ 3. Global shortcuts & search keyboard helpers

describe("matchGlobalShortcut & shortcutLabel", () => {
  it("matches ⌘B, ⌘\\, ⌘., ⌘K, and ⌘⇧O across Meta and Ctrl", () => {
    expect(matchGlobalShortcut({ key: "b", metaKey: true })).toBe("toggle_sidebar");
    expect(matchGlobalShortcut({ key: "B", ctrlKey: true })).toBe("toggle_sidebar");
    expect(matchGlobalShortcut({ key: "\\", metaKey: true })).toBe("toggle_sidebar");
    expect(matchGlobalShortcut({ key: ".", metaKey: true })).toBe("stop");
    expect(matchGlobalShortcut({ key: ".", ctrlKey: true })).toBe("stop");
    expect(matchGlobalShortcut({ key: "k", metaKey: true })).toBe("search");
    expect(matchGlobalShortcut({ key: "o", metaKey: true, shiftKey: true })).toBe("new_chat");
    expect(matchGlobalShortcut({ key: "O", ctrlKey: true, shiftKey: true })).toBe("new_chat");
  });

  it("ignores mismatched modifiers, altKey, and IME composing events", () => {
    expect(matchGlobalShortcut({ key: "b", metaKey: true, shiftKey: true })).toBeNull();
    expect(matchGlobalShortcut({ key: "b", metaKey: true, altKey: true })).toBeNull();
    expect(matchGlobalShortcut({ key: "k", metaKey: true, shiftKey: true })).toBeNull();
    expect(matchGlobalShortcut({ key: ".", metaKey: true, shiftKey: true })).toBeNull();
    expect(matchGlobalShortcut({ key: "o", metaKey: true })).toBeNull();
    expect(matchGlobalShortcut({ key: "k" })).toBeNull();
    expect(matchGlobalShortcut({ key: "k", metaKey: true, isComposing: true })).toBeNull();
  });

  it("formats platform labels for sidebar and stop shortcuts", () => {
    expect(shortcutLabel("\\", { apple: true })).toBe("⌘\\");
    expect(shortcutLabel("\\", { apple: false })).toBe("Ctrl \\");
    expect(shortcutLabel("B", { apple: true })).toBe("⌘B");
    expect(shortcutLabel(".", { apple: true })).toBe("⌘.");
    expect(shortcutLabel(".", { apple: false })).toBe("Ctrl .");
  });
});

describe("Sidebar search roving highlight & key guards", () => {
  it("cycles through flat session results and wraps cleanly", () => {
    expect(nextRovingIndex(-1, 3, "ArrowDown")).toBe(0);
    expect(nextRovingIndex(0, 3, "ArrowDown")).toBe(1);
    expect(nextRovingIndex(2, 3, "ArrowDown")).toBe(0);
    expect(nextRovingIndex(-1, 3, "ArrowUp")).toBe(2);
    expect(nextRovingIndex(0, 3, "ArrowUp")).toBe(2);
    expect(nextRovingIndex(0, 0, "ArrowDown")).toBe(-1);
  });

  it("guards Enter and Escape against IME composition", () => {
    expect(isSubmitEnter({ key: "Enter" })).toBe(true);
    expect(isSubmitEnter({ key: "Enter", isComposing: true })).toBe(false);
    expect(isPlainEscape({ key: "Escape" })).toBe(true);
    expect(isPlainEscape({ key: "Escape", isComposing: true })).toBe(false);
  });
});
