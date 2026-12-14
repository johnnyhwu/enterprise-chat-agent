import { describe, expect, it } from "vitest";
import type { DomainAgentCap } from "@/api/types";
import {
  TKMS_SPACES,
  activeSourceCount,
  allTkmsSpacesSelected,
  defaultTurnOptions,
  isDefaultTurnOptions,
  sanitizeTurnOptions,
  toClientOptions,
  type TurnOptions,
} from "@/lib/turnOptions";

const AGENTS: DomainAgentCap[] = [{ name: "finance-agent", description: "Finance" }];
const ALL = ["policy:general", "policy:hr", "finance:reporting", "it:guides", "ops:runbooks"];
const opts = (patch: Partial<TurnOptions> = {}): TurnOptions => ({ ...defaultTurnOptions(), ...patch });

describe("TKMS_SPACES catalogue", () => {
  it("matches the backend DEFAULT_TKMS_DOCUMENTS spaces exactly", () => {
    expect(TKMS_SPACES.map((s) => s.id)).toEqual(ALL);
    for (const s of TKMS_SPACES) {
      expect(s.label.trim()).not.toBe("");
      expect(s.hint.trim()).not.toBe("");
    }
  });

  it("defaults to all five spaces", () => {
    expect(defaultTurnOptions().tkmsSpaces).toEqual(ALL);
    expect(isDefaultTurnOptions(defaultTurnOptions())).toBe(true);
  });
});

describe("toClientOptions tkms_spaces serialization", () => {
  it("omits tkms_spaces when all 5 spaces are selected (unrestricted)", () => {
    const wire = toClientOptions(opts(), AGENTS);
    expect(wire).not.toHaveProperty("tkms_spaces");
    expect(JSON.parse(JSON.stringify(wire))).not.toHaveProperty("tkms_spaces");
  });

  it("omits tkms_spaces regardless of selection order", () => {
    expect(toClientOptions(opts({ tkmsSpaces: [...ALL].reverse() }), AGENTS)).not.toHaveProperty("tkms_spaces");
  });

  it("sends the subset (in catalogue order) when 1..4 spaces are selected", () => {
    expect(toClientOptions(opts({ tkmsSpaces: ["it:guides", "policy:hr"] }), AGENTS).tkms_spaces).toEqual([
      "policy:hr",
      "it:guides",
    ]);
    expect(toClientOptions(opts({ tkmsSpaces: ["ops:runbooks"] }), AGENTS).tkms_spaces).toEqual(["ops:runbooks"]);
    const four = ALL.slice(0, 4);
    expect(toClientOptions(opts({ tkmsSpaces: four }), AGENTS).tkms_spaces).toEqual(four);
  });

  it("sends tkms_spaces: [] when no space is selected (search disabled)", () => {
    const wire = toClientOptions(opts({ tkmsSpaces: [] }), AGENTS);
    expect(wire).toHaveProperty("tkms_spaces");
    expect(wire.tkms_spaces).toEqual([]);
  });

  it("never sends ids outside the catalogue", () => {
    const wire = toClientOptions(opts({ tkmsSpaces: ["policy:general", "policy:security"] }), AGENTS);
    expect(wire.tkms_spaces).toEqual(["policy:general"]);
  });

  it("keeps the other fields and only lists granted disabled agents", () => {
    const wire = toClientOptions(
      opts({ mode: "deep", requireExecApproval: true, responseStyle: "concise", disabledAgents: ["finance-agent", "ghost"] }),
      AGENTS,
    );
    expect(wire).toEqual({
      mode: "deep",
      disabled_agents: ["finance-agent"],
      require_exec_approval: true,
      response_style: "concise",
    });
  });
});

describe("sanitizeTurnOptions", () => {
  it("resets a selection persisted against the old catalogue to all spaces", () => {
    const legacy = { tkmsSpaces: ["policy:general", "policy:security", "engineering:roadmap"] };
    expect(sanitizeTurnOptions(legacy).tkmsSpaces).toEqual(ALL);
  });

  it("preserves an explicit [] and a valid subset", () => {
    expect(sanitizeTurnOptions({ tkmsSpaces: [] }).tkmsSpaces).toEqual([]);
    expect(sanitizeTurnOptions({ tkmsSpaces: ["ops:runbooks", "policy:hr"] }).tkmsSpaces).toEqual(["policy:hr", "ops:runbooks"]);
  });

  it("falls back to defaults for garbage", () => {
    expect(sanitizeTurnOptions("nope").tkmsSpaces).toEqual(ALL);
    expect(sanitizeTurnOptions({ tkmsSpaces: "x" }).tkmsSpaces).toEqual(ALL);
  });
});

describe("source counting", () => {
  it("counts 5 spaces + enabled agents", () => {
    expect(activeSourceCount(opts(), AGENTS)).toBe(6);
    expect(activeSourceCount(opts({ tkmsSpaces: ["policy:hr"], disabledAgents: ["finance-agent"] }), AGENTS)).toBe(1);
  });

  it("allTkmsSpacesSelected", () => {
    expect(allTkmsSpacesSelected(ALL)).toBe(true);
    expect(allTkmsSpacesSelected(ALL.slice(1))).toBe(false);
    expect(allTkmsSpacesSelected([])).toBe(false);
  });
});
