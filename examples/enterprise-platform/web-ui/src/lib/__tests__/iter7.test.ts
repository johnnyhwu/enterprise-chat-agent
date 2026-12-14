import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { PathNode, Session, StreamEvent } from "@/api/types";
import { computeTurnSegTotals, turnBlockKey } from "@/components/chat/Messages";
import { lexMarkdownBlocks, renderMarkdown, renderMarkdownToken } from "@/lib/markdown";
import { groupPath, supersededSegments } from "@/lib/turns";
import { closeStream, handleEvent, loadSessions } from "@/store/actions";
import { emptyRt, getState, rt, setState, useStore, type LiveTurn } from "@/store/store";

const mkNode = (
  id: string,
  parent_id: string | null,
  node_type: PathNode["node_type"],
  payload: PathNode["payload"],
): PathNode => ({
  id,
  parent_id,
  branch_id: "b1",
  node_type,
  payload,
  created_at: null,
  siblings: [],
  sibling_index: 0,
});

const mkSession = (patch: Partial<Session> = {}): Session => ({
  id: "s1",
  title: "Q4 Planning",
  status: "idle",
  is_running: false,
  active_leaf_id: null,
  active_turn_id: null,
  revision: 1,
  created_at: "2026-01-01T00:00:00Z",
  updated_at: "2026-01-01T00:01:00Z",
  ...patch,
});

// ============================================================================ 1. HITL-resumed turn keys (P0)

describe("HITL-resumed turn React keys (zero duplicate keys, zero remount)", () => {
  it("assigns turn-${id}-seg-0 to pre-HITL history and turn-${id} to the live resumed turn", () => {
    const path: PathNode[] = [
      mkNode("u1", null, "user", { text: "Run plan", turn_id: "T1" }),
      mkNode("a1", "u1", "assistant", {
        turn_id: "T1",
        text: "Step 1 before approval",
        tool_calls: [{ tool_call_id: "c1", tool_name: "exec", arguments: {} }],
      }),
      mkNode("h1", "a1", "hitl", { turn_id: "T1", approval: true, decision: "approve" }),
    ];
    const blocks = groupPath(path);
    const liveTurn: LiveTurn = {
      turnId: "T1",
      thinking: "",
      text: "Step 2 after approval",
      tools: [],
      notices: [],
      citations: [],
      hitl: null,
      done: false,
      outcome: null,
      error: null,
      resumed: true,
    };
    const live = { T1: liveTurn };
    const superseded = supersededSegments(blocks, live);
    const totals = computeTurnSegTotals(blocks, superseded, [liveTurn]);

    expect(superseded.size).toBe(0);
    expect(totals.get("T1")).toBe(2);

    const renderedKeys: string[] = [];
    const seen = new Map<string, number>();
    for (const b of blocks) {
      if (b.kind !== "turn" || superseded.has(b)) continue;
      const idx = seen.get(b.turnId) ?? 0;
      seen.set(b.turnId, idx + 1);
      renderedKeys.push(turnBlockKey(b.turnId, b.nodes[0].id, idx, totals.get(b.turnId) ?? 1));
    }
    renderedKeys.push(`turn-${liveTurn.turnId}`);

    expect(renderedKeys).toEqual(["turn-T1-seg-0", "turn-T1"]);
    expect(new Set(renderedKeys).size).toBe(renderedKeys.length);

    // After completion, the live turn moves into history as the 2nd segment: keys remain identical.
    const completedBlocks = groupPath([
      ...path,
      mkNode("r1", "h1", "tool_result", { tool_call_id: "c1", tool_name: "exec", content: "ok" }),
      mkNode("a2", "r1", "assistant", { turn_id: "T1", text: "Step 2 after approval", final: true }),
    ]);
    const postTotals = computeTurnSegTotals(completedBlocks, new Set(), []);
    const postKeys: string[] = [];
    const postSeen = new Map<string, number>();
    for (const b of completedBlocks) {
      if (b.kind !== "turn") continue;
      const idx = postSeen.get(b.turnId) ?? 0;
      postSeen.set(b.turnId, idx + 1);
      postKeys.push(turnBlockKey(b.turnId, b.nodes[0].id, idx, postTotals.get(b.turnId) ?? 1));
    }
    expect(postKeys).toEqual(["turn-T1-seg-0", "turn-T1"]);
  });

  it("excludes superseded history segments from turnSegTotals", () => {
    const path: PathNode[] = [
      mkNode("u1", null, "user", { text: "Hi", turn_id: "T2" }),
      mkNode("a1", "u1", "assistant", { turn_id: "T2", text: "Partial" }),
    ];
    const blocks = groupPath(path);
    const liveTurn: LiveTurn = {
      turnId: "T2",
      thinking: "",
      text: "Partial streaming...",
      tools: [],
      notices: [],
      citations: [],
      hitl: null,
      done: false,
      outcome: null,
      error: null,
    };
    const superseded = supersededSegments(blocks, { T2: liveTurn });
    const totals = computeTurnSegTotals(blocks, superseded, [liveTurn]);
    expect(superseded.size).toBe(1);
    expect(totals.get("T2")).toBe(1);
  });
});

// ============================================================================ 2. loadSessions structural equality (P2)

describe("loadSessions structural equality", () => {
  beforeEach(() => {
    setState({ sessions: [], sessionsLoaded: false, activeSid: null, per: {} });
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("reuses identical Session references and skips redundant setState when sessions are unchanged", async () => {
    const s1 = mkSession({ id: "s1", title: "Alpha" });
    const s2 = mkSession({ id: "s2", title: "Beta" });

    vi.stubGlobal(
      "fetch",
      vi.fn(async () =>
        new Response(JSON.stringify({ sessions: [{ ...s1 }, { ...s2 }] }), {
          status: 200,
          headers: { "content-type": "application/json" },
        }),
      ),
    );

    await loadSessions();
    expect(getState().sessionsLoaded).toBe(true);
    const firstList = getState().sessions;
    const firstS1 = firstList[0];
    const firstS2 = firstList[1];

    const onChange = vi.fn();
    const unsub = useStore.subscribe(onChange);
    try {
      await loadSessions();
    } finally {
      unsub();
    }

    expect(onChange).not.toHaveBeenCalled();
    expect(getState().sessions).toBe(firstList);
    expect(getState().sessions[0]).toBe(firstS1);
    expect(getState().sessions[1]).toBe(firstS2);
  });

  it("updates only changed sessions while preserving references of unchanged ones", async () => {
    const s1 = mkSession({ id: "s1", title: "Alpha" });
    const s2 = mkSession({ id: "s2", title: "Beta" });

    let pollNum = 0;
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => {
        pollNum++;
        const payload =
          pollNum === 1
            ? [{ ...s1 }, { ...s2 }]
            : [{ ...s1 }, { ...s2, title: "Beta (renamed)" }];
        return new Response(JSON.stringify({ sessions: payload }), {
          status: 200,
          headers: { "content-type": "application/json" },
        });
      }),
    );

    await loadSessions();
    const origS1 = getState().sessions[0];
    const origS2 = getState().sessions[1];

    await loadSessions();
    expect(getState().sessions[0]).toBe(origS1);
    expect(getState().sessions[1]).not.toBe(origS2);
    expect(getState().sessions[1].title).toBe("Beta (renamed)");
  });
});

// ============================================================================ 3. plainCode open-fence streaming vs closed-fence highlight (P1)

describe("plainCode streaming option in renderMarkdownToken", () => {
  it("renders escaped plain code without hljs spans when plainCode is true, and highlights when false", () => {
    const openFence = "```typescript\nconst total: number = a < b ? 1 : 2;\n";
    const { blocks: openBlocks, links: openLinks } = lexMarkdownBlocks(openFence);
    expect(openBlocks).toHaveLength(1);
    expect(openBlocks[0].token.type).toBe("code");
    expect(openBlocks[0].raw.trimEnd().endsWith("```")).toBe(false);

    const plainHtml = renderMarkdownToken(openBlocks[0].token, openLinks, { plainCode: true });
    expect(plainHtml).not.toContain("hljs-keyword");
    expect(plainHtml).toContain("const total: number = a &lt; b ? 1 : 2;");

    const closedFence = "```typescript\nconst total: number = a < b ? 1 : 2;\n```";
    const { blocks: closedBlocks, links: closedLinks } = lexMarkdownBlocks(closedFence);
    expect(closedBlocks[0].raw.trimEnd().endsWith("```")).toBe(true);

    const highlightedHtml = renderMarkdownToken(closedBlocks[0].token, closedLinks, { plainCode: false });
    expect(highlightedHtml).toContain("hljs-keyword");
  });
});

// ============================================================================ 4. Code expand threshold > 20 lines (P2)

describe("code block expand threshold (> 20 lines)", () => {
  it("omits Show all N lines at 20 lines and shows it at 21 lines", () => {
    const twenty = "```js\n" + Array.from({ length: 20 }, (_, i) => `const a${i} = ${i};`).join("\n") + "\n```";
    expect(renderMarkdown(twenty)).not.toContain("data-expand-code");

    const twentyOne = "```js\n" + Array.from({ length: 21 }, (_, i) => `const a${i} = ${i};`).join("\n") + "\n```";
    const html = renderMarkdown(twentyOne);
    expect(html).toContain('data-expand-code="1"');
    expect(html).toContain("Show all 21 lines");
  });
});

// ============================================================================ 5. SSE meta stability & rAF delta batching (P1)

describe("SSE delta batching and meta reference stability", () => {
  const mkEv = (
    event_type: StreamEvent["event_type"],
    payload: Record<string, unknown>,
    id: string,
    created_at: string,
  ): StreamEvent => ({
    session_id: "s-perf",
    event_id: id,
    request_id: "req-1",
    turn_id: "T-perf",
    event_type,
    payload,
    created_at,
  });

  beforeEach(() => {
    setState({ activeSid: "s-perf", per: { "s-perf": emptyRt() }, sessions: [] });
  });

  afterEach(() => {
    closeStream();
    vi.unstubAllGlobals();
  });

  it("does not clone rt.meta when subsequent text_delta events do not change telemetry", () => {
    handleEvent("s-perf", mkEv("text_delta", { delta: "Hello " }, "e1", "2026-01-01T00:00:01.000Z"));
    const metaAfterFirst = rt("s-perf").meta;
    expect(metaAfterFirst["T-perf"]?.startedAt).toBe(Date.parse("2026-01-01T00:00:01.000Z"));

    handleEvent("s-perf", mkEv("text_delta", { delta: "world" }, "e2", "2026-01-01T00:00:02.000Z"));
    expect(rt("s-perf").meta).toBe(metaAfterFirst);
    expect(rt("s-perf").live["T-perf"].text).toBe("Hello world");

    // `done` sets endedAt, so meta IS updated then.
    handleEvent("s-perf", mkEv("done", { outcome: "completed" }, "e3", "2026-01-01T00:00:03.000Z"));
    expect(rt("s-perf").meta).not.toBe(metaAfterFirst);
    expect(rt("s-perf").meta["T-perf"]?.endedAt).toBe(Date.parse("2026-01-01T00:00:03.000Z"));
  });

  it("batches text_delta/thinking per animation frame and flushes synchronously before non-delta events", () => {
    let scheduled: FrameRequestCallback | null = null;
    vi.stubGlobal("requestAnimationFrame", (cb: FrameRequestCallback) => {
      scheduled = cb;
      return 42;
    });
    vi.stubGlobal("cancelAnimationFrame", () => {
      scheduled = null;
    });

    const updates = vi.fn();
    const unsub = useStore.subscribe(updates);
    try {
      handleEvent("s-perf", mkEv("text_delta", { delta: "A" }, "e1", "2026-01-01T00:00:01.000Z"));
      handleEvent("s-perf", mkEv("text_delta", { delta: "B" }, "e2", "2026-01-01T00:00:01.010Z"));
      handleEvent("s-perf", mkEv("thinking", { delta: "hmm" }, "e3", "2026-01-01T00:00:01.020Z"));

      // Still buffered until rAF fires.
      expect(updates).not.toHaveBeenCalled();
      expect(scheduled).not.toBeNull();

      // Fire the single animation frame -> 1 store update for all 3 deltas.
      scheduled!(16);
      expect(updates).toHaveBeenCalledTimes(1);
      expect(rt("s-perf").live["T-perf"].text).toBe("AB");
      expect(rt("s-perf").live["T-perf"].thinking).toBe("hmm");

      // Buffer another delta, then emit `done`: delta flushes synchronously before `done`.
      handleEvent("s-perf", mkEv("text_delta", { delta: "C" }, "e4", "2026-01-01T00:00:02.000Z"));
      handleEvent("s-perf", mkEv("done", { outcome: "completed" }, "e5", "2026-01-01T00:00:03.000Z"));
      expect(rt("s-perf").live["T-perf"].text).toBe("ABC");
      expect(rt("s-perf").live["T-perf"].done).toBe(true);
    } finally {
      unsub();
    }
  });
});
