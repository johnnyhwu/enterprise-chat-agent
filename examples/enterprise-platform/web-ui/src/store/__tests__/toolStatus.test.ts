import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { StreamEvent } from "@/api/types";
import { isTerminalToolStatus, nextToolTiming, toToolStatus } from "@/lib/toolStatus";
import { handleEvent } from "@/store/actions";
import { emptyRt, getState, setState } from "@/store/store";

describe("nextToolTiming", () => {
  it("awaiting_approval does NOT set end", () => {
    const t = nextToolTiming({ start: 100 }, "awaiting_approval", 200);
    expect(t).toEqual({ start: 100 });
    expect(t.end).toBeUndefined();
    expect(nextToolTiming(undefined, "awaiting_approval", 200).end).toBeUndefined();
  });

  it("rejected DOES set end", () => {
    expect(nextToolTiming({ start: 100 }, "rejected", 250)).toEqual({ start: 100, end: 250 });
  });

  it.each(["completed", "done", "error", "rejected", "cancelled", "interrupted"])("%s is terminal and sets end", (s) => {
    expect(isTerminalToolStatus(s)).toBe(true);
    expect(nextToolTiming({ start: 1 }, s, 9).end).toBe(9);
  });

  it("started (re)starts the clock after approval", () => {
    expect(nextToolTiming({ end: 5 }, "started", 10)).toEqual({ start: 10 });
  });

  it("toToolStatus normalises wire values", () => {
    expect(toToolStatus("awaiting_approval")).toBe("awaiting_approval");
    expect(toToolStatus("rejected")).toBe("rejected");
    expect(toToolStatus("done")).toBe("completed");
    expect(toToolStatus("weird")).toBe("started");
  });
});

describe("handleEvent tool_status transitions (SSE reducer)", () => {
  const SID = "s-tools";
  let n = 0;
  const ev = (status: string, at: string, id = "c-exec"): StreamEvent => ({
    event_type: "tool_status",
    session_id: SID,
    turn_id: "t1",
    payload: { tool_call_id: id, tool_name: "exec", status },
    event_id: `e${++n}`,
    request_id: null,
    created_at: at,
  });
  const ms = (iso: string) => new Date(iso).getTime();

  beforeEach(() => {
    vi.useFakeTimers(); // debounced refresh timers never escape a test
    // terminal statuses trigger a queue refresh: keep it off the network
    vi.stubGlobal("fetch", vi.fn(async () => new Response(JSON.stringify({ items: [] }), { headers: { "content-type": "application/json" } })));
    setState({ activeSid: SID, per: { [SID]: emptyRt() }, sessions: [] });
  });
  afterEach(() => {
    vi.useRealTimers();
    vi.unstubAllGlobals();
  });

  it("awaiting_approval keeps the tool open; rejected closes it", () => {
    handleEvent(SID, ev("awaiting_approval", "2026-01-01T00:00:01.000Z"));
    let rt = getState().per[SID];
    expect(rt.toolTimes["c-exec"].end).toBeUndefined();
    expect(rt.live.t1.tools).toEqual([{ id: "c-exec", name: "exec", status: "awaiting_approval" }]);

    handleEvent(SID, ev("rejected", "2026-01-01T00:00:04.000Z"));
    rt = getState().per[SID];
    expect(rt.toolTimes["c-exec"].end).toBe(ms("2026-01-01T00:00:04.000Z"));
    expect(rt.live.t1.tools[0].status).toBe("rejected");
  });

  it("approved path: awaiting_approval → started → completed measures only the run", () => {
    handleEvent(SID, ev("awaiting_approval", "2026-01-01T00:00:01.000Z"));
    handleEvent(SID, ev("started", "2026-01-01T00:00:10.000Z"));
    expect(getState().per[SID].toolTimes["c-exec"]).toEqual({ start: ms("2026-01-01T00:00:10.000Z") });
    handleEvent(SID, ev("completed", "2026-01-01T00:00:12.000Z"));
    const t = getState().per[SID].toolTimes["c-exec"];
    expect(t.end! - t.start!).toBe(2000);
    expect(getState().per[SID].live.t1.tools[0].status).toBe("completed");
  });

  it("a cancelled turn marks held-back calls as cancelled", () => {
    handleEvent(SID, ev("awaiting_approval", "2026-01-01T00:00:01.000Z"));
    handleEvent(SID, {
      event_type: "done",
      session_id: SID,
      turn_id: "t1",
      payload: { outcome: "cancelled" },
      event_id: `e${++n}`,
      request_id: null,
      created_at: "2026-01-01T00:00:02.000Z",
    });
    expect(getState().per[SID].live.t1.tools[0].status).toBe("cancelled");
  });
});
