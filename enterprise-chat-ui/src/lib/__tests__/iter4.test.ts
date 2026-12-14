import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { createCopyFeedback, copyText, COPY_FEEDBACK_MS } from "@/lib/hooks";
import { NARROW_MAX, NARROW_QUERY } from "@/lib/interaction";
import { bootstrap, resetIdentityState, toggleSidebar } from "@/store/actions";
import {
  MAX_TOASTS,
  clearToasts,
  dismissToast,
  emptyRt,
  getState,
  pauseToast,
  resumeToast,
  setState,
  toast,
  toastDuration,
  toastRegions,
} from "@/store/store";

// ============================================================================ 1. Toasts

describe("toasts", () => {
  beforeEach(() => {
    vi.useFakeTimers();
    clearToasts();
  });
  afterEach(() => {
    clearToasts();
    vi.useRealTimers();
  });

  it("routes errors to the role=alert region and others to the polite region", () => {
    toast("saved", "success");
    toast("boom", "error");
    toast("fyi");
    const { polite, alert } = toastRegions(getState().toasts);
    expect(polite.map((t) => t.text)).toEqual(["saved", "fyi"]);
    expect(alert.map((t) => t.text)).toEqual(["boom"]);
  });

  it("caps visible toasts at MAX_TOASTS (3), dropping the oldest", () => {
    expect(MAX_TOASTS).toBe(3);
    for (const n of ["a", "b", "c", "d", "e"]) toast(n);
    expect(getState().toasts.map((t) => t.text)).toEqual(["c", "d", "e"]);
  });

  it("auto-dismisses after the kind-specific duration", () => {
    toast("info");
    toast("err", "error");
    vi.advanceTimersByTime(toastDuration("info"));
    expect(getState().toasts.map((t) => t.text)).toEqual(["err"]);
    vi.advanceTimersByTime(toastDuration("error") - toastDuration("info"));
    expect(getState().toasts).toEqual([]);
  });

  it("dismissToast removes immediately and its timer never fires on a later toast", () => {
    toast("x", "error");
    const id = getState().toasts[0].id;
    dismissToast(id);
    expect(getState().toasts).toEqual([]);
    toast("y");
    vi.advanceTimersByTime(toastDuration("error"));
    expect(getState().toasts).toEqual([]); // y expired on its own (3.8s), nothing threw
  });

  it("dismissing an unknown id is a no-op", () => {
    toast("keep");
    dismissToast(99_999);
    expect(getState().toasts.map((t) => t.text)).toEqual(["keep"]);
  });

  it("pauses the countdown on hover/focus and resumes with the remaining time", () => {
    toast("read me", "error"); // 6000ms
    const id = getState().toasts[0].id;
    vi.advanceTimersByTime(2000);
    pauseToast(id);
    vi.advanceTimersByTime(60_000); // user reads for a minute
    expect(getState().toasts).toHaveLength(1);
    resumeToast(id);
    vi.advanceTimersByTime(3999);
    expect(getState().toasts).toHaveLength(1);
    vi.advanceTimersByTime(1);
    expect(getState().toasts).toEqual([]);
  });

  it("resume grants a minimum grace period when almost expired", () => {
    toast("t"); // 3800ms
    const id = getState().toasts[0].id;
    vi.advanceTimersByTime(3700);
    pauseToast(id);
    resumeToast(id);
    vi.advanceTimersByTime(1000);
    expect(getState().toasts).toHaveLength(1);
    vi.advanceTimersByTime(500);
    expect(getState().toasts).toEqual([]);
  });

  it("double pause / double resume are idempotent", () => {
    toast("t");
    const id = getState().toasts[0].id;
    pauseToast(id);
    pauseToast(id);
    resumeToast(id);
    resumeToast(id);
    vi.advanceTimersByTime(toastDuration("info"));
    expect(getState().toasts).toEqual([]);
  });
});

// ============================================================================ 5. identity switch

describe("identity switch hygiene", () => {
  const dirty = () =>
    setState({
      me: { user_id: "alice" } as never,
      sessions: [{ id: "s1" } as never],
      activeSid: "s1",
      per: { s1: { ...emptyRt(), draft: "alice secret draft" } },
      homeDraft: "alice unsent text",
      sidebarQuery: "salary",
      canvas: { kind: "text", title: "Alice chart", text: "private" },
      artifactsOpen: true,
      connAttempts: 4,
      toasts: [{ id: 1, kind: "info", text: "alice toast" }],
    });

  const expectClean = () => {
    const s = getState();
    expect(s.me).toBeNull();
    expect(s.sessions).toEqual([]);
    expect(s.activeSid).toBeNull();
    expect(s.per).toEqual({});
    expect(s.homeDraft).toBe("");
    expect(s.sidebarQuery).toBe("");
    expect(s.canvas).toBeNull();
    expect(s.artifactsOpen).toBe(false);
    expect(s.connAttempts).toBe(0);
  };

  it("resetIdentityState clears draft, search, canvas, drawer and per-session drafts", () => {
    dirty();
    resetIdentityState();
    expectClean();
    expect(getState().toasts).toEqual([]);
  });

  it("bootstrap (used by switchIdentity / sign-in) starts from a clean slate even when /me fails", async () => {
    vi.stubGlobal("sessionStorage", { getItem: () => null, setItem: () => undefined, removeItem: () => undefined });
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => new Response(JSON.stringify({ detail: "Unauthorized" }), { status: 401, headers: { "content-type": "application/json" } })),
    );
    dirty();
    await bootstrap();
    expectClean();
    expect(getState().authError).toBeTruthy();
    vi.unstubAllGlobals();
  });
});

// ============================================================================ 6. breakpoint / sidebar persistence

describe("narrow breakpoint", () => {
  it("NARROW_QUERY matches exactly the widths below md", () => {
    expect(NARROW_QUERY).toBe(`(max-width: ${NARROW_MAX - 1}px)`);
  });

  it("toggling the overlay drawer on a narrow viewport does not overwrite the desktop preference", () => {
    const store = new Map<string, string>();
    vi.stubGlobal("localStorage", { getItem: (k: string) => store.get(k) ?? null, setItem: (k: string, v: string) => store.set(k, v) });
    vi.stubGlobal("window", { innerWidth: 375 });
    setState({ sidebarOpen: true });
    toggleSidebar();
    expect(getState().sidebarOpen).toBe(false);
    expect(store.has("enterprise-chat.sidebar")).toBe(false);

    vi.stubGlobal("window", { innerWidth: 1280 });
    toggleSidebar();
    expect(store.get("enterprise-chat.sidebar")).toBe("1");
    vi.unstubAllGlobals();
  });
});

// ============================================================================ 8. copy feedback

describe("copy feedback", () => {
  beforeEach(() => vi.useFakeTimers());
  afterEach(() => vi.useRealTimers());

  it("flips copied only after a successful write, then resets", async () => {
    const states: boolean[] = [];
    const ctl = createCopyFeedback({ onCopied: (v) => states.push(v), write: async () => undefined });
    expect(await ctl.copy("hi")).toBe(true);
    expect(states).toEqual([true]);
    vi.advanceTimersByTime(COPY_FEEDBACK_MS);
    expect(states).toEqual([true, false]);
  });

  it("a failed write never shows copied and reports the error", async () => {
    const states: boolean[] = [];
    const onError = vi.fn();
    const ctl = createCopyFeedback({
      onCopied: (v) => states.push(v),
      onError,
      write: async () => {
        throw new Error("denied");
      },
    });
    expect(await ctl.copy("hi")).toBe(false);
    vi.advanceTimersByTime(COPY_FEEDBACK_MS * 2);
    expect(states).toEqual([]);
    expect(onError).toHaveBeenCalledOnce();
  });

  it("rapid second click restarts the reset timer instead of clearing early", async () => {
    const states: boolean[] = [];
    const ctl = createCopyFeedback({ onCopied: (v) => states.push(v), write: async () => undefined });
    await ctl.copy("a");
    vi.advanceTimersByTime(1000);
    await ctl.copy("b");
    vi.advanceTimersByTime(1000); // 2000ms after first click: old timer would have reset by now
    expect(states).toEqual([true, true]);
    vi.advanceTimersByTime(COPY_FEEDBACK_MS - 1000);
    expect(states).toEqual([true, true, false]);
  });

  it("dispose cancels a pending reset (unmount)", async () => {
    const states: boolean[] = [];
    const ctl = createCopyFeedback({ onCopied: (v) => states.push(v), write: async () => undefined });
    await ctl.copy("a");
    ctl.dispose();
    vi.advanceTimersByTime(COPY_FEEDBACK_MS);
    expect(states).toEqual([true]);
  });

  it("copyText rejects when the Clipboard API fails and execCommand returns false", async () => {
    const ta = { value: "", style: {} as Record<string, string>, select: vi.fn(), remove: vi.fn() };
    vi.stubGlobal("navigator", { clipboard: { writeText: () => Promise.reject(new Error("insecure context")) } });
    vi.stubGlobal("document", { createElement: () => ta, body: { appendChild: vi.fn() }, execCommand: () => false });
    await expect(copyText("x")).rejects.toThrow("copy failed");
    expect(ta.remove).toHaveBeenCalled();
    vi.unstubAllGlobals();
  });

  it("copyText resolves via the execCommand fallback when it succeeds", async () => {
    const ta = { value: "", style: {} as Record<string, string>, select: vi.fn(), remove: vi.fn() };
    vi.stubGlobal("navigator", { clipboard: { writeText: () => Promise.reject(new Error("insecure context")) } });
    vi.stubGlobal("document", { createElement: () => ta, body: { appendChild: vi.fn() }, execCommand: () => true });
    await expect(copyText("x")).resolves.toBeUndefined();
    expect(ta.value).toBe("x");
    vi.unstubAllGlobals();
  });
});
