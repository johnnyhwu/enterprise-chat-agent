import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { PathNode, StreamEvent } from "@/api/types";
import { toCsvMatrix } from "@/lib/format";
import { normalizeGrid } from "@/lib/grid";
import { overlayCount, pushOverlay, resetOverlays } from "@/lib/overlayStack";
import { canEditUserNode, groupPath, liveTurnView, persistedToolIds, supersededSegments } from "@/lib/turns";
import { bootstrap, closeStream, handleEvent, loadSessions, send, switchIdentity } from "@/store/actions";
import { emptyRt, getState, rt, setState, type LiveTurn } from "@/store/store";

// ============================================================================ 1. First-message editing

describe("first-message editing (canEditUserNode)", () => {
  it("allows editing the root user message when parent_id is null", () => {
    expect(canEditUserNode({ parent_id: null, payload: { text: "Hello" } })).toBe(true);
  });

  it("allows editing follow-up user messages", () => {
    expect(canEditUserNode({ parent_id: "n1", payload: { text: "Follow up" } })).toBe(true);
  });

  it("disallows editing injected user messages", () => {
    expect(canEditUserNode({ parent_id: null, payload: { text: "Steered", injected: true } })).toBe(false);
    expect(canEditUserNode({ parent_id: "n1", payload: { text: "Steered", injected: true } })).toBe(false);
  });
});

// ============================================================================ 2. Duplicate-header CSV export (A4)

describe("positional CSV export & grid column normalization (A4)", () => {
  it("exports distinct column values when two columns share the same header label", () => {
    const spec = normalizeGrid({
      title: "Quarterly",
      columns: [
        { field: "q1", headerName: "營收" },
        { field: "q2", headerName: "營收" },
      ],
      rows: [
        { q1: 100, q2: 250 },
        { q1: 120, q2: 310 },
      ],
    });
    expect(spec).not.toBeNull();
    expect(spec!.columns).toEqual([
      { field: "q1", header: "營收" },
      { field: "q2", header: "營收" },
    ]);
    const csv = toCsvMatrix(
      spec!.columns.map((c) => c.header),
      spec!.rows.map((r) => spec!.columns.map((c) => r[c.field])),
    );
    expect(csv).toBe("營收,營收\n100,250\n120,310");
  });

  it("still formula-escapes dangerous headers and cells in positional CSV", () => {
    const csv = toCsvMatrix(["=SUM(A1:A2)", "+Total"], [["=cmd()", "ok"]]);
    expect(csv).toBe("'=SUM(A1:A2),'+Total\n'=cmd(),ok");
  });

  it("deduplicates columns with the same field while keeping the first occurrence", () => {
    const spec = normalizeGrid({
      columns: [
        { field: "rev", headerName: "Revenue" },
        { field: "rev", headerName: "Revenue Duplicate" },
        { field: "cost", headerName: "Cost" },
      ],
      rows: [{ rev: 10, cost: 4 }],
    });
    expect(spec!.columns).toEqual([
      { field: "rev", header: "Revenue" },
      { field: "cost", header: "Cost" },
    ]);
  });
});

// ============================================================================ 3. Overlay dynamic scope (A3)

describe("overlayStack dynamic scope for modal ↔ docked transitions (A3)", () => {
  afterEach(() => {
    resetOverlays();
  });

  it("keeps a single registration when scope switches between modal (undefined) and scoped element", () => {
    const onClose = vi.fn();
    let docked = false;
    const fakeEl = { contains: () => false } as unknown as HTMLElement;
    const remove = pushOverlay(onClose, {
      scope: () => (docked ? fakeEl : undefined),
    });
    expect(overlayCount()).toBe(1);
    docked = true;
    expect(overlayCount()).toBe(1);
    remove();
    expect(overlayCount()).toBe(0);
  });
});

// ============================================================================ 4. HITL resume preserving earlier saved parts (A6)

describe("HITL resume keeps prior persisted segments visible (A6)", () => {
  const mkNode = (
    id: string,
    parent_id: string | null,
    node_type: PathNode["node_type"],
    payload: PathNode["payload"],
  ): PathNode => ({
    id,
    parent_id,
    branch_id: null,
    node_type,
    payload,
    created_at: null,
    siblings: [],
    sibling_index: 0,
  });

  const userNode = mkNode("n-user", null, "user", { text: "Run plan" });
  const preHitlAssistant = mkNode("n-a1", "n-user", "assistant", {
    turn_id: "T1",
    text: "Segment A before approval",
    tool_calls: [{ tool_call_id: "c1", tool_name: "sql_query", arguments: {} }],
  });
  const hitlNode = mkNode("n-hitl", "n-a1", "hitl", {
    turn_id: "T1",
    approval: true,
    decision: "approve",
  });

  it("does not supersede pre-HITL segments when live[T1] is resumed, and filters persisted tools from live view", () => {
    const blocks = groupPath([userNode, preHitlAssistant, hitlNode]);
    const lt: LiveTurn = {
      turnId: "T1",
      thinking: "",
      text: "Segment B after approval",
      tools: [
        { id: "c1", name: "sql_query", status: "completed" },
        { id: "c2", name: "chart_build", status: "started" },
      ],
      notices: [],
      citations: [],
      hitl: null,
      done: false,
      outcome: null,
      error: null,
      resumed: true,
    };
    const live = { T1: lt };
    const superseded = supersededSegments(blocks, live);
    expect(superseded.size).toBe(0);

    const alreadyShown = persistedToolIds(blocks, "T1", superseded);
    expect(alreadyShown.has("c1")).toBe(true);
    expect(alreadyShown.has("c2")).toBe(false);

    const view = liveTurnView(lt, emptyRt(), alreadyShown);
    expect(view.text).toBe("Segment B after approval");
    expect(view.tools.map((t) => t.id)).toEqual(["c2"]);
  });

  it("resets live text/tools and sets resumed=true when post-HITL events arrive on the same turn", () => {
    setState({ activeSid: "s-hitl", per: { "s-hitl": emptyRt() } });
    let seq = 1;
    const emit = (event_type: StreamEvent["event_type"], payload: Record<string, unknown>) =>
      handleEvent("s-hitl", {
        session_id: "s-hitl",
        event_id: `e-${seq++}`,
        request_id: "req-1",
        turn_id: "T1",
        event_type,
        payload,
        created_at: new Date().toISOString(),
      });

    emit("text_delta", { delta: "Part A" });
    emit("hitl_prompt", { prompt_id: "p1", kind: "approval", message: "Proceed?" });
    emit("done", { outcome: "waiting_hitl" });

    expect(rt("s-hitl").live["T1"].text).toBe("Part A");
    expect(rt("s-hitl").live["T1"].outcome).toBe("waiting_hitl");

    // Post-approval event resumes the same turn id.
    emit("text_delta", { delta: "Part B" });
    const resumed = rt("s-hitl").live["T1"];
    expect(resumed.resumed).toBe(true);
    expect(resumed.text).toBe("Part B");
    expect(resumed.hitl).toBeNull();
  });
});

// ============================================================================ 5. Stale identity refreshTimer & loadSessions + Home send failure (A1, A2)

class FakeEventSource {
  static CONNECTING = 0;
  static OPEN = 1;
  static CLOSED = 2;
  readyState = 0;
  onopen: (() => void) | null = null;
  onerror: (() => void) | null = null;
  onmessage: ((m: { data: string }) => void) | null = null;
  constructor(public url: string) {}
  close() {
    this.readyState = 2;
  }
}

describe("identity switch cancellation (A1) & home-screen send failure draft preservation (A2)", () => {
  beforeEach(() => {
    vi.stubGlobal("EventSource", FakeEventSource);
    const store = new Map<string, string>();
    vi.stubGlobal("sessionStorage", {
      getItem: (k: string) => store.get(k) ?? null,
      setItem: (k: string, v: string) => store.set(k, v),
      removeItem: (k: string) => store.delete(k),
    });
    vi.stubGlobal("localStorage", {
      getItem: (k: string) => store.get(k) ?? null,
      setItem: (k: string, v: string) => store.set(k, v),
      removeItem: (k: string) => store.delete(k),
    });
    setState({ activeSid: null, per: {}, sessions: [], toasts: [], me: null, conn: "offline", connAttempts: 0, authError: null });
  });

  afterEach(() => {
    closeStream();
    vi.useRealTimers();
    vi.unstubAllGlobals();
  });

  it("clears scheduled refreshTimer on switchIdentity so old sid is never fetched with the new token (A1)", async () => {
    vi.useFakeTimers();
    const nodesCalls: string[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string) => {
        const u = String(url);
        if (u.includes("/nodes")) {
          nodesCalls.push(u);
          return new Response(JSON.stringify({ detail: "Not found" }), { status: 404, headers: { "content-type": "application/json" } });
        }
        if (u.includes("/me")) {
          return new Response(
            JSON.stringify({
              user_id: "u2",
              display_name: "User Two",
              department: "Eng",
              persona_title: "Eng",
              roles: [],
              capabilities: { domain_agents: [], skills: [], mcp_tools: [] },
            }),
            { status: 200, headers: { "content-type": "application/json" } },
          );
        }
        if (u.includes("/health")) {
          return new Response(JSON.stringify({ version: "1", storage: "mem", dispatch_mode: "local" }), {
            status: 200,
            headers: { "content-type": "application/json" },
          });
        }
        return new Response(JSON.stringify({ sessions: [], items: [] }), { status: 200, headers: { "content-type": "application/json" } });
      }),
    );

    setState({ activeSid: "old-sid", per: { "old-sid": emptyRt() } });
    // `done` schedules a 150ms refreshTimer for `old-sid`.
    handleEvent("old-sid", {
      session_id: "old-sid",
      event_id: "e-1",
      request_id: "req-1",
      event_type: "done",
      turn_id: "t1",
      payload: { outcome: "completed" },
      created_at: new Date().toISOString(),
    });

    // Switch identity before the 150ms timer fires.
    await switchIdentity("dev-token-user-2");
    await vi.advanceTimersByTimeAsync(250);

    expect(nodesCalls).toEqual([]);
    expect(getState().toasts.filter((t) => t.kind === "error")).toEqual([]);
  });

  it("ignores an in-flight loadSessions response from a previous identity after bootstrap (A1)", async () => {
    let resolveStale!: (res: Response) => void;
    let listCalls = 0;
    vi.stubGlobal(
      "fetch",
      vi.fn((url: string) => {
        const u = String(url);
        if (u.includes("/sessions?")) {
          listCalls++;
          if (listCalls === 1) {
            return new Promise<Response>((r) => {
              resolveStale = r;
            });
          }
          return Promise.resolve(
            new Response(JSON.stringify({ sessions: [] }), { status: 200, headers: { "content-type": "application/json" } }),
          );
        }
        if (u.includes("/me")) {
          return Promise.resolve(
            new Response(
              JSON.stringify({
                user_id: "u2",
                display_name: "User Two",
                department: "Eng",
                persona_title: "Eng",
                roles: [],
                capabilities: { domain_agents: [], skills: [], mcp_tools: [] },
              }),
              { status: 200, headers: { "content-type": "application/json" } },
            ),
          );
        }
        return Promise.resolve(
          new Response(JSON.stringify({ version: "1", storage: "mem", dispatch_mode: "local", items: [] }), {
            status: 200,
            headers: { "content-type": "application/json" },
          }),
        );
      }),
    );

    // Start a loadSessions under generation N.
    const staleReq = loadSessions();
    // Bootstrap advances bootGen to N+1 and finishes with empty sessions.
    await bootstrap();
    expect(getState().sessions).toEqual([]);

    // Now the stale request from generation N resolves with another user's session.
    resolveStale(
      new Response(
        JSON.stringify({
          sessions: [{ id: "leaked-s1", title: "Private", status: "idle", is_running: false, created_at: null, updated_at: null }],
        }),
        { status: 200, headers: { "content-type": "application/json" } },
      ),
    );
    await staleReq;

    expect(getState().sessions).toEqual([]);
  });

  it("preserves the typed prompt as the new session draft when the first home-screen send fails (A2)", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string, init?: RequestInit) => {
        const u = String(url);
        if (u.endsWith("/sessions") && init?.method === "POST") {
          return new Response(
            JSON.stringify({ id: "s-new", title: "Analyze Q4", status: "idle", is_running: false, created_at: null, updated_at: null }),
            { status: 200, headers: { "content-type": "application/json" } },
          );
        }
        if (u.includes("/messages")) {
          return new Response(JSON.stringify({ detail: "Guardrail blocked" }), {
            status: 400,
            headers: { "content-type": "application/json" },
          });
        }
        return new Response(JSON.stringify({ sessions: [], items: [] }), { status: 200, headers: { "content-type": "application/json" } });
      }),
    );

    const prompt = "Analyze Q4 revenue breakdown by region";
    const ok = await send(prompt);

    expect(ok).toBe(false);
    expect(getState().activeSid).toBe("s-new");
    expect(rt("s-new").draft).toBe(prompt);
    expect(getState().toasts.some((t) => t.kind === "error" && t.text.includes("Guardrail blocked"))).toBe(true);
  });
});
