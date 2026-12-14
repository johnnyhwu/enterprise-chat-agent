import { describe, expect, it } from "vitest";
import type { PathNode } from "@/api/types";
import { AssistantTurn, MessageList, turnBlockKey } from "@/components/chat/Messages";
import { humanToolLabel } from "@/components/chat/TurnParts";
import { emptyRt, type LiveTurn, type SessionRt } from "@/store/store";

const makeNode = (id: string, node_type: PathNode["node_type"], payload: PathNode["payload"]): PathNode => ({
  id,
  parent_id: null,
  branch_id: "b1",
  node_type,
  payload,
  created_at: null,
  siblings: [],
  sibling_index: 0,
});

describe("stable turn key across live -> history transition (B3)", () => {
  it("uses turn-${turnId} for both live and persisted history turns", () => {
    const liveTurn: LiveTurn = {
      turnId: "t-42",
      thinking: "",
      text: "Hello world",
      tools: [],
      notices: [],
      citations: [],
      hitl: null,
      done: true,
      outcome: "completed",
      error: null,
    };

    const liveRt: SessionRt = {
      ...emptyRt(),
      optimistic: { content: "Hi", turnId: "t-42" },
      live: { "t-42": liveTurn },
    };

    const historyRt: SessionRt = {
      ...emptyRt(),
      treeLoaded: true,
      tree: {
        session: {
          id: "s1",
          title: "Test",
          status: "idle",
          is_running: false,
          active_leaf_id: "n2",
          active_turn_id: null,
          revision: 2,
          created_at: null,
          updated_at: null,
        },
        active_path: [
          makeNode("n1", "user", { text: "Hi", turn_id: "t-42" }),
          makeNode("n2", "assistant", { text: "Hello world", turn_id: "t-42", final: true }),
        ],
        completed_turn_ids: ["t-42"],
        branches: [],
        node_count: 2,
      },
    };

    const liveList = MessageList({ sid: "s1", rtState: liveRt, session: null });
    const historyList = MessageList({ sid: "s1", rtState: historyRt, session: null });

    const liveChildren = liveList.props.children as JSX.Element[];
    const historyChildren = historyList.props.children as JSX.Element[];

    const liveAssistant = liveChildren.find((el) => el.type === AssistantTurn);
    const historyAssistant = historyChildren.find((el) => el.type === AssistantTurn);

    expect(liveAssistant?.key).toBe("turn-t-42");
    expect(historyAssistant?.key).toBe("turn-t-42");
    expect(liveAssistant?.key).toBe(historyAssistant?.key);

    // Optimistic user bubble and persisted user message also share a stable key
    expect(liveChildren[0].key).toBe("user-t-42");
    expect(historyChildren[0].key).toBe("user-t-42");
  });

  it("assigns unique keys to split HITL turn segments while keeping the final segment on turn-${turnId}", () => {
    expect(turnBlockKey("t-1", "n1", 0, 1)).toBe("turn-t-1");
    expect(turnBlockKey("t-1", "n1", 0, 2)).toBe("turn-t-1-seg-0");
    expect(turnBlockKey("t-1", "n2", 1, 2)).toBe("turn-t-1");
    expect(turnBlockKey("", "n3", 0, 1)).toBe("n3");
  });
});

describe("human-readable tool labels (R5)", () => {
  it("maps known enterprise tools to calm human labels", () => {
    expect(humanToolLabel("tkms_search", true)).toBe("Searching knowledge base");
    expect(humanToolLabel("tkms_search", false)).toBe("Searched knowledge base");
    expect(humanToolLabel("call_agent", true)).toBe("Consulting domain agent");
    expect(humanToolLabel("call_agent", false)).toBe("Consulted domain agent");
    expect(humanToolLabel("exec", false)).toBe("Ran code");
    expect(humanToolLabel("custom_report_gen", false)).toBe("Custom report gen");
  });
});
