import { describe, expect, it } from "vitest";
import type { NodePayload, NodeType, PathNode, Session } from "@/api/types";
import { groupPath, historyTurnView, hitlResponseSummary, isApprovalPrompt, type Block } from "@/lib/turns";
import { emptyRt } from "@/store/store";

let seq = 0;
const node = (node_type: NodeType, payload: NodePayload): PathNode => ({
  id: `n${++seq}`,
  parent_id: null,
  branch_id: "b1",
  node_type,
  payload,
  created_at: null,
  siblings: [],
  sibling_index: 0,
});

const session = (patch: Partial<Session> = {}): Session => ({
  id: "s1",
  title: "t",
  status: "idle",
  is_running: false,
  active_leaf_id: null,
  active_turn_id: null,
  revision: 1,
  created_at: null,
  updated_at: null,
  ...patch,
});

const turnBlocks = (blocks: Block[]) => blocks.filter((b): b is Extract<Block, { kind: "turn" }> => b.kind === "turn");

const execCall = { tool_call_id: "c-exec", tool_name: "exec", arguments: { code: "print(1)" } };

/** user → assistant(exec call held for approval) — the Plan Mode suspension point. */
const planModeWaitingPath = (): PathNode[] => [
  node("user", { text: "run it" }),
  node("assistant", { turn_id: "t1", text: "", tool_calls: [execCall] }),
];

describe("Plan Mode exec approval survives reload", () => {
  it("reconstructs a tool_approval HITL prompt and marks the call awaiting_approval", () => {
    const [turn] = turnBlocks(groupPath(planModeWaitingPath()));
    const view = historyTurnView(turn, emptyRt(), session({ status: "waiting_hitl", active_turn_id: "t1" }));
    expect(view.hitl).not.toBeNull();
    expect(isApprovalPrompt(view.hitl!)).toBe(true);
    expect(view.hitl).toMatchObject({
      kind: "tool_approval",
      question: "Approve running exec?",
      options: ["approve", "reject"],
      allow_free_text: true,
      tool_call_id: "c-exec",
    });
    expect(view.hitl!.tool_calls).toEqual([execCall]);
    expect(view.tools).toEqual([expect.objectContaining({ id: "c-exec", name: "exec", status: "awaiting_approval" })]);
  });

  it("only gates calls without results and names each tool once", () => {
    const path = [
      node("user", { text: "go" }),
      node("assistant", {
        turn_id: "t1",
        tool_calls: [
          { tool_call_id: "c0", tool_name: "search_tkms", arguments: {} },
          { tool_call_id: "c1", tool_name: "exec", arguments: { code: "a" } },
          { tool_call_id: "c2", tool_name: "exec", arguments: { code: "b" } },
        ],
      }),
      node("tool_result", { tool_call_id: "c0", tool_name: "search_tkms", content: "ok" }),
    ];
    const [turn] = turnBlocks(groupPath(path));
    const view = historyTurnView(turn, emptyRt(), session({ status: "waiting_hitl", active_turn_id: "t1" }));
    expect(view.hitl?.question).toBe("Approve running exec?");
    expect(view.hitl?.tool_calls?.map((c) => c.tool_call_id)).toEqual(["c1", "c2"]);
    expect(view.tools.map((t) => t.status)).toEqual(["completed", "awaiting_approval", "awaiting_approval"]);
  });

  it("still reconstructs ask_user questions (not as approval)", () => {
    const path = [
      node("user", { text: "q" }),
      node("assistant", {
        turn_id: "t1",
        tool_calls: [{ tool_call_id: "c-ask", tool_name: "ask_user", arguments: { question: "PDF?", options: ["Yes", "No"] } }],
      }),
    ];
    const [turn] = turnBlocks(groupPath(path));
    const view = historyTurnView(turn, emptyRt(), session({ status: "waiting_hitl", active_turn_id: "t1" }));
    expect(view.hitl).toMatchObject({ kind: "question", question: "PDF?", options: ["Yes", "No"], allow_free_text: true });
    expect(isApprovalPrompt(view.hitl!)).toBe(false);
  });

  it("shows no prompt when the session is not waiting on this turn", () => {
    const [turn] = turnBlocks(groupPath(planModeWaitingPath()));
    expect(historyTurnView(turn, emptyRt(), session()).hitl).toBeNull();
    expect(historyTurnView(turn, emptyRt(), session({ status: "waiting_hitl", active_turn_id: "other" })).hitl).toBeNull();
    expect(historyTurnView(turn, emptyRt(), null).hitl).toBeNull();
  });

  it("resolves the approved call from the segment after the HITL node", () => {
    const path = [
      ...planModeWaitingPath(),
      node("hitl", { tool_call_id: "c-exec", turn_id: "t1", approval: true, decision: "approve", feedback: "approve" }),
      node("tool_result", { tool_call_id: "c-exec", tool_name: "exec", content: "1" }),
      node("assistant", { turn_id: "t1", text: "Done: 1", final: true }),
    ];
    const blocks = groupPath(path);
    expect(blocks.map((b) => b.kind)).toEqual(["user", "turn", "hitl", "turn"]);
    const [first, second] = turnBlocks(blocks);
    const v1 = historyTurnView(first, emptyRt(), session());
    expect(v1.tools).toEqual([expect.objectContaining({ id: "c-exec", status: "completed" })]);
    expect(historyTurnView(second, emptyRt(), session()).text).toBe("Done: 1");
  });

  it("maps a rejected synthetic tool result to `rejected`", () => {
    const path = [
      ...planModeWaitingPath(),
      node("hitl", { tool_call_id: "c-exec", turn_id: "t1", approval: true, decision: "reject", feedback: "too risky" }),
      node("tool_result", {
        tool_call_id: "c-exec",
        tool_name: "exec",
        content: "ERROR: the user REJECTED this action.",
        is_error: true,
        metadata: { synthetic: true, rejected: true },
      }),
      node("assistant", { turn_id: "t1", text: "OK, not running it.", final: true }),
    ];
    const [first] = turnBlocks(groupPath(path));
    expect(historyTurnView(first, emptyRt(), session()).tools[0].status).toBe("rejected");
  });
});

describe("hitlResponseSummary (HITL_RESPONSE history bubble)", () => {
  it("formats approval responses ({ approval, decision, feedback }) as non-empty text", () => {
    for (const [decision, label] of [
      ["approve", "Approved"],
      ["reject", "Rejected"],
      ["cancel", "Cancelled"],
    ] as const) {
      const r = hitlResponseSummary({ approval: true, decision, feedback: "" });
      expect(r.decision).toBe(decision);
      expect(r.label).toBe(label);
      expect(r.text).toBe(label);
      expect(r.text.trim()).not.toBe("");
    }
  });

  it("shows real feedback next to the badge, hides button boilerplate", () => {
    expect(hitlResponseSummary({ approval: true, decision: "reject", feedback: "Use the staging DB" })).toMatchObject({
      label: "Rejected",
      detail: "Use the staging DB",
      text: "Use the staging DB",
    });
    expect(hitlResponseSummary({ approval: true, decision: "approve", feedback: "approve" }).detail).toBeNull();
    expect(hitlResponseSummary({ approval: true, decision: "cancel", feedback: "Cancelled by user" }).detail).toBeNull();
  });

  it("formats { decision, answer } (ask_user reject / cancel) without leaking server text", () => {
    const rej = hitlResponseSummary({
      decision: "reject",
      answer: "ERROR: the user REJECTED this action. Feedback: nope.",
      feedback: "nope",
    });
    expect(rej).toMatchObject({ label: "Rejected", detail: "nope" });
    const cancel = hitlResponseSummary({ decision: "cancel", answer: "[The user cancelled this request]" });
    expect(cancel).toMatchObject({ label: "Cancelled", detail: null, text: "Cancelled" });
  });

  it("keeps plain ask_user answers as-is (no badge)", () => {
    expect(hitlResponseSummary({ answer: "Yes, board-ready PDF" })).toMatchObject({
      decision: null,
      label: null,
      text: "Yes, board-ready PDF",
    });
    expect(hitlResponseSummary({ decision: "approve", answer: "Q3 only" })).toMatchObject({ label: null, text: "Q3 only" });
  });

  it("never returns empty text, even for an empty payload", () => {
    expect(hitlResponseSummary({}).text).not.toBe("");
  });
});
