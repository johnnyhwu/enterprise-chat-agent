import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { api } from "@/api/client";
import { answerHitl, cancelHitl, cancelTurn } from "@/store/actions";
import { emptyRt, setState } from "@/store/store";

type Call = { url: string; method: string; body: unknown };

let calls: Call[] = [];
let responder: (url: string) => { status: number; body: unknown } = () => ({ status: 202, body: { status: "accepted" } });

beforeEach(() => {
  vi.useFakeTimers(); // debounced refresh + toast timers never escape a test
  calls = [];
  responder = () => ({ status: 202, body: { status: "accepted" } });
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string, init: RequestInit = {}) => {
      calls.push({ url, method: init.method ?? "GET", body: init.body ? JSON.parse(String(init.body)) : undefined });
      const r = responder(url);
      return new Response(JSON.stringify(r.body), { status: r.status, headers: { "content-type": "application/json" } });
    }),
  );
});
afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

const hitlCalls = () => calls.filter((c) => c.url.includes("/hitl/"));

describe("api.submitHitl", () => {
  it.each(["approve", "reject", "cancel"] as const)("forwards decision=%s in the JSON body", async (decision) => {
    await api.submitHitl("s 1", "t1", "some answer", decision);
    expect(calls).toHaveLength(1);
    expect(calls[0]).toEqual({
      url: "/api/v1/sessions/s%201/hitl/t1",
      method: "POST",
      body: { answer: "some answer", decision },
    });
  });

  it("omits decision when not given (backwards compatible)", async () => {
    await api.submitHitl("s1", "t1", "Yes");
    expect(calls[0].body).toEqual({ answer: "Yes" });
  });

  it("never sends a user_id", async () => {
    await api.submitHitl("s1", "t1", "x", "approve");
    expect(JSON.stringify(calls[0].body)).not.toContain("user_id");
  });
});

describe("HITL actions send the 3-way decision", () => {
  const SID = "s1";
  beforeEach(() => {
    setState({
      activeSid: null,
      per: { [SID]: emptyRt() },
      sessions: [
        {
          id: SID,
          title: "t",
          status: "waiting_hitl",
          is_running: false,
          active_leaf_id: null,
          active_turn_id: "t1",
          revision: 1,
          created_at: null,
          updated_at: null,
        },
      ],
    });
  });

  it("approve with feedback", async () => {
    expect(await answerHitl(SID, "t1", "  ship it ", "approve")).toBe(true);
    expect(hitlCalls()[0].body).toEqual({ answer: "ship it", decision: "approve" });
  });

  it("reject with optional feedback", async () => {
    await answerHitl(SID, "t1", "use staging", "reject");
    await answerHitl(SID, "t1", "", "reject");
    expect(hitlCalls().map((c) => c.body)).toEqual([
      { answer: "use staging", decision: "reject" },
      { answer: "Rejected by user", decision: "reject" },
    ]);
  });

  it("approve requires an answer", async () => {
    expect(await answerHitl(SID, "t1", "   ", "approve")).toBe(false);
    expect(calls).toHaveLength(0);
  });

  it("card Cancel sends decision=cancel with a short message", async () => {
    await cancelHitl(SID, "t1");
    expect(hitlCalls()[0].body).toEqual({ answer: "Cancelled by user", decision: "cancel" });
  });

  it("composer Stop while WAITING_HITL calls the session cancel endpoint", async () => {
    responder = (url) =>
      url.endsWith("/cancel")
        ? { status: 202, body: { session_id: SID, turn_id: "t1", signalled: true } }
        : { status: 202, body: { status: "accepted" } };
    await cancelTurn(SID);
    expect(calls[0]).toMatchObject({ url: "/api/v1/sessions/s1/cancel", method: "POST" });
    expect(hitlCalls()).toHaveLength(0);
  });

  it("composer Stop falls back to decision=cancel when the server did not signal", async () => {
    responder = (url) =>
      url.endsWith("/cancel")
        ? { status: 202, body: { session_id: SID, turn_id: "t1", signalled: false } }
        : { status: 202, body: { status: "accepted" } };
    await cancelTurn(SID);
    expect(calls[0].url).toBe("/api/v1/sessions/s1/cancel");
    expect(hitlCalls()[0].body).toEqual({ answer: "Cancelled by user", decision: "cancel" });
  });
});
