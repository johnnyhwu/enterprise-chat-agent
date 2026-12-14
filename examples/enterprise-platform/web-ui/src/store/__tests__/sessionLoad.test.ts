import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { closeStream, reconnectNow, refreshTree, retrySession, selectSession } from "@/store/actions";
import { emptyRt, getState, rt, setState } from "@/store/store";

const SID = "s1";

const tree = {
  session: { id: SID, title: "Q3 review", status: "idle", is_running: false, created_at: null, updated_at: null },
  active_path: [],
  branches: [],
  completed_turn_ids: [],
};

let nodesStatus = 503;
const opened: string[] = [];
const instances: FakeEventSource[] = [];
const getLastSource = (): FakeEventSource => instances[instances.length - 1];

class FakeEventSource {
  static CONNECTING = 0;
  static OPEN = 1;
  static CLOSED = 2;
  readyState = 0;
  onopen: (() => void) | null = null;
  onerror: (() => void) | null = null;
  onmessage: ((m: { data: string }) => void) | null = null;
  url: string;
  constructor(url: string) {
    this.url = url;
    opened.push(url);
    instances.push(this);
  }
  close() {
    this.readyState = 2;
  }
}

beforeEach(() => {
  opened.length = 0;
  instances.length = 0;
  nodesStatus = 503;
  vi.stubGlobal("EventSource", FakeEventSource);
  vi.stubGlobal("sessionStorage", { getItem: () => null, setItem: () => undefined, removeItem: () => undefined });
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string) => {
      if (String(url).includes("/nodes")) {
        return nodesStatus === 200
          ? new Response(JSON.stringify(tree), { status: 200, headers: { "content-type": "application/json" } })
          : new Response(JSON.stringify({ detail: "Upstream unavailable" }), {
              status: nodesStatus,
              headers: { "content-type": "application/json" },
            });
      }
      if (String(url).includes("/me")) {
        return new Response(JSON.stringify({ detail: "expired" }), { status: 401, headers: { "content-type": "application/json" } });
      }
      return new Response(JSON.stringify({ items: [], sessions: [] }), { status: 200, headers: { "content-type": "application/json" } });
    }),
  );
  setState({ activeSid: null, per: {}, sessions: [], toasts: [], me: null, conn: "offline", connAttempts: 0, authError: null });
});

afterEach(() => {
  closeStream();
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

describe("session load error + retry (iter3 #3)", () => {
  it("a 503 on first load sets loadError (no infinite spinner) and skips the stream", async () => {
    await selectSession(SID);
    const r = rt(SID);
    expect(r.treeLoaded).toBe(false);
    expect(r.loadError).toBeTruthy();
    expect(opened).toHaveLength(0);
  });

  it("Retry clears the error, loads the tree and opens the stream", async () => {
    await selectSession(SID);
    expect(rt(SID).loadError).toBeTruthy();
    nodesStatus = 200;
    await retrySession(SID);
    const r = rt(SID);
    expect(r.loadError).toBeNull();
    expect(r.treeLoaded).toBe(true);
    expect(opened).toHaveLength(1);
  });

  it("a failed background refresh of an already-loaded tree stays silent", async () => {
    setState({ activeSid: SID, per: { [SID]: { ...emptyRt(), treeLoaded: true } } });
    await refreshTree(SID);
    expect(rt(SID).loadError).toBeNull();
    expect(rt(SID).treeLoaded).toBe(true);
  });

  it("404 still removes the session instead of showing the error state", async () => {
    nodesStatus = 404;
    setState({ sessions: [tree.session as never] });
    await selectSession(SID);
    expect(getState().sessions).toHaveLength(0);
    expect(getState().activeSid).toBeNull();
    expect(rt(SID).loadError).toBeNull();
  });
});

describe("SSE reconnect with backoff (iter3 #8)", () => {
  it("counts failures, backs off, resets on open, and Reconnect resets attempts", async () => {
    vi.useFakeTimers();
    nodesStatus = 200;
    await selectSession(SID);
    expect(opened).toHaveLength(1);

    // Server closes the stream → we reopen after 1s, then 2s.
    const first = getLastSource();
    first.readyState = FakeEventSource.CLOSED;
    first.onerror?.();
    expect(getState().connAttempts).toBe(1);
    expect(getState().conn).toBe("reconnecting");
    vi.advanceTimersByTime(999);
    expect(opened).toHaveLength(1);
    vi.advanceTimersByTime(1);
    expect(opened).toHaveLength(2);

    const second = getLastSource();
    second.readyState = FakeEventSource.CLOSED;
    second.onerror?.();
    expect(getState().connAttempts).toBe(2);
    vi.advanceTimersByTime(2000);
    expect(opened).toHaveLength(3);

    getLastSource().onopen?.();
    expect(getState().conn).toBe("live");
    expect(getState().connAttempts).toBe(0);

    setState({ connAttempts: 5, conn: "offline" });
    reconnectNow();
    expect(getState().connAttempts).toBe(0);
    expect(opened).toHaveLength(4);
  });

  it("after repeated failures an expired token (401 on /me) routes to the sign-in screen", async () => {
    vi.useFakeTimers();
    nodesStatus = 200;
    await selectSession(SID);
    for (let i = 0; i < 3; i++) {
      const es = getLastSource();
      es.readyState = FakeEventSource.CLOSED;
      es.onerror?.();
      if (i < 2) vi.advanceTimersByTime(5000);
    }
    expect(getState().conn).toBe("offline");
    await vi.waitFor(() => expect(getState().authError).toMatch(/expired/i));
  });
});
