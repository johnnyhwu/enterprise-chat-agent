import { createElement as h } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it, vi } from "vitest";
import type { HitlPrompt, NodePayload, NodeType, PathNode, Session } from "@/api/types";
import { MessageList } from "@/components/chat/Messages";
import { ActivityDisclosure, activityStatus, approvalToolLabel, HitlCard, PAUSED_LABEL } from "@/components/chat/TurnParts";
import { sessionRowStatus } from "@/components/Sidebar";
import { escapeTargetsPopover } from "@/lib/hooks";
import {
  composerControls,
  createEditGuard,
  hitlLayout,
  lockState,
  queueModeLabel,
  sidebarCounts,
  splitApprovalArgs,
} from "@/lib/interaction";
import { isImeComposing, isModEnter, isPlainEscape, isSubmitEnter, nextRovingIndex } from "@/lib/keys";
import { approvalPrompt, canAnswerFromComposer, hitlResponseSummary, pendingHitl } from "@/lib/turns";
import { emptyRt, type LiveTurn, type SessionRt } from "@/store/store";

// ------------------------------------------------------------------ fixtures

let seq = 0;
const node = (node_type: NodeType, payload: NodePayload, patch: Partial<PathNode> = {}): PathNode => ({
  id: `n${++seq}`,
  parent_id: null,
  branch_id: "b1",
  node_type,
  payload,
  created_at: null,
  siblings: [],
  sibling_index: 0,
  ...patch,
});

const session = (patch: Partial<Session> = {}): Session => ({
  id: "s1",
  title: "Session",
  status: "idle",
  is_running: false,
  active_leaf_id: null,
  active_turn_id: null,
  revision: 1,
  created_at: null,
  updated_at: null,
  ...patch,
});

const question = (options: string[], allow_free_text = true): HitlPrompt => ({
  kind: "question",
  question: "Which region?",
  options,
  allow_free_text,
});

const execCall = {
  tool_call_id: "c-exec",
  tool_name: "exec",
  arguments: { code: "import pandas as pd\ndf.groupby('region').sum()", language: "python" },
};

const liveTurn = (patch: Partial<LiveTurn> = {}): LiveTurn => ({
  turnId: "t1",
  thinking: "",
  text: "",
  tools: [],
  notices: [],
  citations: [],
  hitl: null,
  done: false,
  outcome: null,
  error: null,
  ...patch,
});

/** Strip tags so assertions read like visible text. */
const visible = (html: string) => html.replace(/<[^>]+>/g, " ").replace(/\s+/g, " ");

// ------------------------------------------------------------------ #4 IME Enter helper

describe("IME-safe Enter helpers (#4)", () => {
  it("treats Safari's post-compositionend Enter (keyCode 229, isComposing=false) as composing", () => {
    const safari = { key: "Enter", keyCode: 229, isComposing: false, nativeEvent: { isComposing: false, keyCode: 229 } };
    expect(isImeComposing(safari)).toBe(true);
    expect(isSubmitEnter(safari)).toBe(false);
  });

  it("treats Chrome's composing Enter (nativeEvent.isComposing) as composing", () => {
    const chrome = { key: "Enter", keyCode: 13, nativeEvent: { isComposing: true, keyCode: 13 } };
    expect(isSubmitEnter(chrome)).toBe(false);
    expect(isModEnter({ ...chrome, metaKey: true })).toBe(false);
  });

  it("treats key=Process (IME candidate key) as composing", () => {
    expect(isImeComposing({ key: "Process" })).toBe(true);
  });

  it("accepts a plain Enter and rejects Shift+Enter / other keys", () => {
    const enter = { key: "Enter", keyCode: 13, nativeEvent: { isComposing: false, keyCode: 13 } };
    expect(isSubmitEnter(enter)).toBe(true);
    expect(isSubmitEnter({ ...enter, shiftKey: true })).toBe(false);
    expect(isSubmitEnter({ key: "a", keyCode: 65 })).toBe(false);
  });

  it("isModEnter requires ⌘ or Ctrl", () => {
    expect(isModEnter({ key: "Enter", metaKey: true })).toBe(true);
    expect(isModEnter({ key: "Enter", ctrlKey: true })).toBe(true);
    expect(isModEnter({ key: "Enter" })).toBe(false);
  });

  it("isPlainEscape ignores an Escape that dismisses the IME candidate window", () => {
    expect(isPlainEscape({ key: "Escape" })).toBe(true);
    expect(isPlainEscape({ key: "Escape", nativeEvent: { isComposing: true } })).toBe(false);
  });

  it("nextRovingIndex wraps ArrowUp/ArrowDown and supports Home/End", () => {
    expect(nextRovingIndex(-1, 3, "ArrowDown")).toBe(0);
    expect(nextRovingIndex(2, 3, "ArrowDown")).toBe(0);
    expect(nextRovingIndex(0, 3, "ArrowUp")).toBe(2);
    expect(nextRovingIndex(-1, 3, "ArrowUp")).toBe(2);
    expect(nextRovingIndex(1, 3, "Home")).toBe(0);
    expect(nextRovingIndex(1, 3, "End")).toBe(2);
    expect(nextRovingIndex(1, 3, "a")).toBe(-1);
    expect(nextRovingIndex(0, 0, "ArrowDown")).toBe(-1);
  });
});

// ------------------------------------------------------------------ #1 / #2 composer controls

describe("composer controls (#1 Stop always visible, #2 waiting_hitl routing)", () => {
  it("keeps Stop visible while the agent runs AND the user is typing", () => {
    const c = composerControls({ busy: true, waiting: false, hasText: true });
    expect(c.showStop).toBe(true);
    expect(c.stopPrimary).toBe(false);
    expect(c.showSend).toBe(true);
    expect(c.sendAction).toBe("queue");
    expect(c.sendLabel).toBe("Add to queue");
    expect(c.showSteer).toBe(true);
    expect(c.showQueueMode).toBe(true);
  });

  it("makes Stop the primary control when the draft is empty", () => {
    const c = composerControls({ busy: true, waiting: false, hasText: false });
    expect(c.showStop).toBe(true);
    expect(c.stopPrimary).toBe(true);
    expect(c.showSend).toBe(false);
    expect(c.stopLabel).toBe("Stop generating");
  });

  it("keeps Cancel visible in waiting_hitl even with a draft", () => {
    const c = composerControls({ busy: false, waiting: true, hasText: true, hitl: approvalPrompt([execCall]) });
    expect(c.showStop).toBe(true);
    expect(c.stopLabel).toBe("Cancel this turn");
    expect(c.showSteer).toBe(false);
  });

  it("hides Stop when idle", () => {
    const c = composerControls({ busy: false, waiting: false, hasText: true });
    expect(c.showStop).toBe(false);
    expect(c.sendAction).toBe("send");
    expect(c.sendLabel).toBe("Send");
    expect(c.showQueueMode).toBe(false);
  });

  it("routes a free-text ask_user answer to the HITL answer, never the queue", () => {
    const c = composerControls({ busy: false, waiting: true, hasText: true, hitl: question([]) });
    expect(c.sendAction).toBe("answer");
    expect(c.sendLabel).toBe("Send answer");
    expect(c.showQueueMode).toBe(false);
    expect(c.placeholder).toMatch(/Enter sends it to the agent/);
  });

  it("does not route approvals or options-only questions; explains the queue instead", () => {
    const approval = composerControls({ busy: false, waiting: true, hasText: true, hitl: approvalPrompt([execCall]) });
    expect(approval.sendAction).toBe("queue");
    expect(approval.placeholder).toMatch(/Approve or reject above/);
    const optionsOnly = composerControls({ busy: false, waiting: true, hasText: true, hitl: question(["EU", "US"], false) });
    expect(optionsOnly.sendAction).toBe("queue");
    expect(optionsOnly.placeholder).toMatch(/Pick an option above/);
  });
});

describe("pendingHitl selector (#2)", () => {
  it("returns the live SSE prompt for the active turn", () => {
    const prompt = question(["EU", "US"]);
    const rt: SessionRt = { ...emptyRt(), live: { t1: liveTurn({ hitl: prompt, done: true, outcome: "waiting_hitl" }) } };
    const got = pendingHitl(rt, session({ status: "waiting_hitl", active_turn_id: "t1" }));
    expect(got).toBe(prompt);
    expect(canAnswerFromComposer(got)).toBe(true);
  });

  it("reconstructs an ask_user prompt from history after a reload", () => {
    const askCall = { tool_call_id: "c-ask", tool_name: "ask_user", arguments: { question: "Which region?", options: [] } };
    const rt: SessionRt = {
      ...emptyRt(),
      tree: {
        session: session({ status: "waiting_hitl", active_turn_id: "t1" }),
        active_path: [node("user", { text: "report" }), node("assistant", { turn_id: "t1", tool_calls: [askCall] })],
        completed_turn_ids: [],
        branches: [],
        node_count: 2,
      },
    };
    const got = pendingHitl(rt, session({ status: "waiting_hitl", active_turn_id: "t1" }));
    expect(got?.question).toBe("Which region?");
    expect(canAnswerFromComposer(got)).toBe(true);
  });

  it("marks a Plan Mode approval as not answerable from the composer", () => {
    const rt: SessionRt = { ...emptyRt(), live: { t1: liveTurn({ hitl: approvalPrompt([execCall]), done: true }) } };
    const got = pendingHitl(rt, session({ status: "waiting_hitl", active_turn_id: "t1" }));
    expect(got).not.toBeNull();
    expect(canAnswerFromComposer(got)).toBe(false);
  });

  it("returns null when the session isn't waiting", () => {
    const rt: SessionRt = { ...emptyRt(), live: { t1: liveTurn({ hitl: question([]) }) } };
    expect(pendingHitl(rt, session({ status: "running", is_running: true, active_turn_id: "t1" }))).toBeNull();
    expect(pendingHitl(rt, null)).toBeNull();
    expect(canAnswerFromComposer(question([], false))).toBe(false);
  });
});

// ------------------------------------------------------------------ #5 QueueRow edit guard

describe("QueueRow one-shot edit guard (#5)", () => {
  it("Enter then blur saves exactly once", () => {
    const g = createEditGuard();
    const patch = vi.fn();
    g.start();
    expect(g.finish(true, "edited", "orig", patch)).toBe(true); // Enter
    expect(g.finish(true, "edited", "orig", patch)).toBe(false); // blur on unmount
    expect(patch).toHaveBeenCalledTimes(1);
    expect(patch).toHaveBeenCalledWith("edited");
  });

  it("Escape then blur saves nothing (abandoned edit stays abandoned)", () => {
    const g = createEditGuard();
    const patch = vi.fn();
    g.start();
    g.finish(false, "half-typed", "orig", patch); // Escape
    g.finish(true, "half-typed", "orig", patch); // stale-closure blur
    expect(patch).not.toHaveBeenCalled();
    expect(g.active).toBe(false);
  });

  it("skips unchanged or blank content, and re-arms on the next edit", () => {
    const g = createEditGuard();
    const patch = vi.fn();
    g.start();
    g.finish(true, "  orig  ", "orig", patch);
    g.start();
    g.finish(true, "   ", "orig", patch);
    expect(patch).not.toHaveBeenCalled();
    g.start();
    expect(g.active).toBe(true);
    g.finish(true, " new ", "orig", patch);
    expect(patch).toHaveBeenCalledWith("new");
  });

  it("ignores finish() before start()", () => {
    const patch = vi.fn();
    expect(createEditGuard().finish(true, "x", "y", patch)).toBe(false);
    expect(patch).not.toHaveBeenCalled();
  });
});

// ------------------------------------------------------------------ #6 / #7 HITL cards

describe("HITL card layout matrix (#6)", () => {
  it("approval prompt → Approve primary, Reject…, Cancel turn", () => {
    const l = hitlLayout(approvalPrompt([execCall]));
    expect(l).toMatchObject({ variant: "approval", primaryLabel: "Approve", feedbackLabel: "Reject…", stopLabel: "Cancel turn" });
    expect(l.submitLabel).toBe("Reject & let agent adjust");
  });

  it("≥2 options → the options are the buttons, no Approve", () => {
    const l = hitlLayout(question(["EU", "US", "APAC"]));
    expect(l.variant).toBe("choices");
    expect(l.primaryLabel).toBeNull();
    expect(l.options).toEqual(["EU", "US", "APAC"]);
    expect(l.feedbackLabel).toBe("Other answer…");
  });

  it("1 option → a single primary labelled with it", () => {
    const l = hitlLayout(question(["Use last quarter"]));
    expect(l.variant).toBe("single");
    expect(l.primaryLabel).toBe("Use last quarter");
  });

  it("0 options → open textarea with Send answer", () => {
    const l = hitlLayout(question([]));
    expect(l).toMatchObject({ variant: "open", initialMode: "feedback", submitLabel: "Send answer", primaryLabel: null });
  });

  it("options-only question offers no free-text entry; duplicate/blank options are dropped", () => {
    const l = hitlLayout(question(["A", "A", " ", "B"], false));
    expect(l.options).toEqual(["A", "B"]);
    expect(l.feedbackLabel).toBeNull();
  });
});

describe("HitlCard rendered labels (#6 / #7)", () => {
  const render = (prompt: HitlPrompt) => renderToStaticMarkup(h(HitlCard, { sid: "s1", turnId: "t1", prompt }));

  it("multi-option question shows the options and never an Approve button", () => {
    const html = render(question(["EU", "US"]));
    const text = visible(html);
    expect(text).not.toMatch(/Approve/);
    expect(html.match(/data-testid="hitl-option"/g)).toHaveLength(2);
    expect(text).toContain("EU");
    expect(text).toContain("US");
    expect(text).toContain("Other answer…");
    expect(html).not.toContain("btn-danger");
  });

  it("open question shows 'Your answer' + disabled 'Send answer' and no Approve", () => {
    const html = render(question([]));
    const text = visible(html);
    expect(text).not.toMatch(/Approve/);
    expect(text).toContain("Your answer");
    expect(html).toMatch(/<textarea/);
    expect(html).toMatch(/<button[^>]*disabled=""[^>]*class="btn btn-primary"[^>]*>.*Send answer/);
  });

  it("approval card shows tool label, raw name, code verbatim, Reject vs Cancel help and ⌘↵ hint", () => {
    const html = render(approvalPrompt([execCall]));
    const text = visible(html);
    expect(text).toContain("Approval needed");
    expect(text).toContain("Approve");
    expect(text).toContain("Reject…");
    expect(text).toContain("Cancel turn");
    expect(text).toContain("Reject lets the agent try another approach · Cancel turn stops it");
    expect(text).toContain("Run code");
    expect(html).toContain(">exec<");
    // First call open by default, code shown with real newlines (not escaped JSON).
    expect(html).toMatch(/<details open=""/);
    expect(html).toContain("import pandas as pd\ndf.groupby(&#x27;region&#x27;).sum()");
    expect(html).toMatch(/class="kbd[^"]*">(⌘↵|Ctrl\+↵)</);
    expect(html).toMatch(/role="group" aria-labelledby="[^"]+"/);
  });

  it("approval card with several calls opens only the first", () => {
    const second = { tool_call_id: "c2", tool_name: "sql_query", arguments: { sql: "select 1" } };
    const html = render(approvalPrompt([execCall, second]));
    expect(html.match(/<details/g)).toHaveLength(2);
    expect(html.match(/<details open=""/g)).toHaveLength(1);
    expect(visible(html)).toContain("2 actions are waiting for your approval");
  });

  it("approvalToolLabel uses imperative wording", () => {
    expect(approvalToolLabel("exec")).toBe("Run code");
    expect(approvalToolLabel("tkms_search")).toBe("Search knowledge base");
  });

  it("splitApprovalArgs lifts the salient field and summarises it", () => {
    const a = splitApprovalArgs(execCall.arguments);
    expect(a.primary).toEqual({ key: "code", value: execCall.arguments.code });
    expect(a.rest).toEqual({ language: "python" });
    expect(a.summary).toBe("python · import pandas as pd df.groupby('region').sum()");
    expect(splitApprovalArgs({ n: 1 })).toEqual({ primary: null, rest: { n: 1 }, summary: null });
  });

  it("history bubble summary exposes the approved tool when recorded", () => {
    expect(hitlResponseSummary({ approval: true, decision: "approve", tool_name: "exec" }).tool).toBe("exec");
    expect(hitlResponseSummary({ approval: true, decision: "approve" }).tool).toBeNull();
  });
});

// ------------------------------------------------------------------ #12a activity paused state

describe("Activity disclosure while paused on HITL (#12a)", () => {
  const tools = [{ id: "c-exec", name: "exec", status: "awaiting_approval" as const }];

  it("shows the waiting label, not 'Worked for…', while paused", () => {
    const html = renderToStaticMarkup(
      h(ActivityDisclosure, { thinking: "plan", tools, domain: [], notices: [], running: false, paused: true, elapsedMs: 4000 }),
    );
    expect(html).toContain(PAUSED_LABEL);
    expect(PAUSED_LABEL).toBe("⏸ Waiting for your input…");
    expect(html).not.toContain("Worked for");
    expect(html).toContain('data-status="paused"');
  });

  it("shows 'Worked for…' once finished", () => {
    const html = renderToStaticMarkup(
      h(ActivityDisclosure, { thinking: "plan", tools: [], domain: [], notices: [], running: false, elapsedMs: 4000 }),
    );
    expect(html).toContain("Worked for");
    expect(html).not.toContain(PAUSED_LABEL);
  });

  it("activityStatus: paused wins over running/done", () => {
    expect(activityStatus(true)).toBe("running");
    expect(activityStatus(false)).toBe("done");
    expect(activityStatus(false, true)).toBe("paused");
    expect(activityStatus(true, true)).toBe("paused");
  });

  it("a live turn parked on HITL renders the paused row in the message list", () => {
    const rt: SessionRt = {
      ...emptyRt(),
      live: { t1: liveTurn({ thinking: "plan", tools, hitl: approvalPrompt([execCall]), done: true, outcome: "waiting_hitl" }) },
    };
    const html = renderToStaticMarkup(MessageList({ sid: "s1", rtState: rt, session: session({ status: "waiting_hitl", active_turn_id: "t1" }) }));
    expect(html).toContain(PAUSED_LABEL);
    expect(html).not.toContain("Worked for");
  });
});

// ------------------------------------------------------------------ #3 / #11 edit & branch guards

describe("Edit and branch switcher locked while running / waiting_hitl (#3 / #11)", () => {
  const rtWithEditedMessage = (): SessionRt => {
    const siblings = [
      { node_id: "u1", branch_id: "b1" },
      { node_id: "u1b", branch_id: "b2" },
    ];
    return {
      ...emptyRt(),
      treeLoaded: true,
      tree: {
        session: session(),
        active_path: [
          node("user", { text: "first" }, { id: "root" }),
          node("assistant", { text: "ok", turn_id: "t0", final: true }),
          node("user", { text: "second", turn_id: "t1" }, { id: "u1b", parent_id: "root", siblings, sibling_index: 1 }),
        ],
        completed_turn_ids: ["t0"],
        branches: [],
        node_count: 3,
      },
    };
  };
  const render = (s: Session) => renderToStaticMarkup(MessageList({ sid: "s1", rtState: rtWithEditedMessage(), session: s }));
  const editBtn = (html: string) => html.match(/<button[^>]*data-testid="edit-message"[^>]*>/)?.[0] ?? "";
  const prevBtn = (html: string) => html.match(/<button[^>]*aria-label="Previous version"[^>]*>/)?.[0] ?? "";

  it("disables Edit and the version switcher during waiting_hitl, with a reason", () => {
    const html = render(session({ status: "waiting_hitl", active_turn_id: "t1" }));
    expect(editBtn(html)).toContain('disabled=""');
    expect(prevBtn(html)).toContain('disabled=""');
    expect(html).toContain("Finish or cancel the pending request first");
    expect(html).toContain('aria-label="Version 2 of 2"');
  });

  it("disables Edit and the version switcher while running", () => {
    const html = render(session({ status: "running", is_running: true, active_turn_id: "t1" }));
    expect(editBtn(html)).toContain('disabled=""');
    expect(prevBtn(html)).toContain('disabled=""');
    expect(html).toContain("Available when the agent finishes");
  });

  it("enables them when idle", () => {
    const html = render(session());
    expect(editBtn(html)).not.toContain("disabled");
    expect(prevBtn(html)).not.toContain("disabled");
  });

  it("lockState reasons", () => {
    expect(lockState(session())).toMatchObject({ locked: false, reason: null });
    expect(lockState(null)).toMatchObject({ locked: false });
    expect(lockState(session({ status: "waiting_hitl" }))).toMatchObject({ locked: true, waiting: true, busy: false });
    expect(lockState(session({ is_running: true }))).toMatchObject({ locked: true, busy: true });
  });
});

// ------------------------------------------------------------------ #8 / #9 / #10 sidebar & popovers

describe("Sidebar status and counters (#8)", () => {
  const sessions = [
    session({ id: "a", status: "running", is_running: true }),
    session({ id: "b", status: "running", is_running: true }),
    session({ id: "c", status: "waiting_hitl", updated_at: "2026-12-01T00:00:00Z" }),
    session({ id: "d", status: "waiting_hitl", updated_at: "2026-12-02T00:00:00Z" }),
    session({ id: "e" }),
  ];

  it("excludes the active session from background counts and surfaces waiting sessions", () => {
    const c = sidebarCounts(sessions, "a");
    expect(c.bgRunning).toBe(1);
    expect(c.bgWaiting.map((s) => s.id)).toEqual(["d", "c"]);
    expect(sidebarCounts(sessions, "d").bgWaiting.map((s) => s.id)).toEqual(["c"]);
    expect(sidebarCounts(sessions, null).bgRunning).toBe(2);
  });

  it("row status gives waiting priority and hides unread for the active row", () => {
    expect(sessionRowStatus(sessions[2], false, true)).toBe("waiting");
    expect(sessionRowStatus(sessions[0], false, false)).toBe("running");
    expect(sessionRowStatus(sessions[4], false, true)).toBe("unread");
    expect(sessionRowStatus(sessions[4], true, true)).toBeNull();
  });
});

describe("Scoped popover Escape (#10)", () => {
  const fakeEl = (children: unknown[] = []) => ({ contains: (n: unknown) => n === fakeRoot || children.includes(n) }) as unknown as HTMLElement;
  const inside = {} as Element;
  const outside = {} as Element;
  const body = {} as Element;
  const fakeRoot = fakeEl([inside]);

  it("closes only when focus is inside the popover or on <body>", () => {
    expect(escapeTargetsPopover(fakeRoot, inside, body)).toBe(true);
    expect(escapeTargetsPopover(fakeRoot, body, body)).toBe(true);
    expect(escapeTargetsPopover(fakeRoot, null, body)).toBe(true);
    expect(escapeTargetsPopover(fakeRoot, outside, body)).toBe(false);
    expect(escapeTargetsPopover(null, inside, body)).toBe(false);
  });

  it("queue mode labels are plain language", () => {
    expect(queueModeLabel("next_iter")).toBe("Next step");
    expect(queueModeLabel("after_turn")).toBe("After this turn");
    expect(queueModeLabel("force_steer")).toBe("Steer now");
    expect(queueModeLabel("weird")).toBe("weird");
    expect(queueModeLabel(undefined)).toBe("");
  });
});
