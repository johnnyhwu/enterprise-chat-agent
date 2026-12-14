import { describe, expect, it } from "vitest";
import type { NodePayload, PathNode } from "@/api/types";
import { extractImageRefs, groupPath } from "@/lib/turns";

describe("extractImageRefs", () => {
  it("returns lightweight refs from a user node payload", () => {
    const p: NodePayload = {
      text: "what is in this chart?",
      attachment_ids: ["a1"],
      image_refs: [
        {
          artifact_id: "a1",
          display_artifact_id: "a1-disp",
          filename: "chart.png",
          virtual_path: "/uploads/chart.png",
          media_type: "image/png",
          orig_width: 1568,
          orig_height: 882,
          disp_width: 784,
          disp_height: 441,
        },
      ],
    };
    expect(extractImageRefs(p)).toEqual([p.image_refs![0]]);
  });

  it("is empty when there are no refs (no base64 expected anywhere)", () => {
    expect(extractImageRefs({ text: "hi" })).toEqual([]);
    expect(extractImageRefs(undefined)).toEqual([]);
    expect(extractImageRefs({ image_refs: "nope" as never })).toEqual([]);
  });

  it("keeps only known keys — stray inline data / base64 is dropped", () => {
    const refs = extractImageRefs({
      image_refs: [{ artifact_id: "a1", data: "iVBORw0KGgo=", base64: "AAAA", url: "data:image/png;base64,AAAA" } as never],
    });
    expect(refs).toEqual([{ artifact_id: "a1" }]);
    expect(JSON.stringify(refs)).not.toMatch(/base64|iVBOR/);
  });

  it("skips malformed entries and invalid dimensions", () => {
    const refs = extractImageRefs({
      image_refs: [null, 3, { filename: "x.png" }, { artifact_id: "" }, { artifact_id: "ok", orig_width: -1, orig_height: "882", disp_width: 640 }] as never,
    });
    expect(refs).toEqual([{ artifact_id: "ok", disp_width: 640 }]);
  });

  it("image_refs survive grouping of a user node", () => {
    const user: PathNode = {
      id: "u1",
      parent_id: null,
      branch_id: "b1",
      node_type: "user",
      payload: { text: "look", image_refs: [{ artifact_id: "a9" }] },
      created_at: null,
      siblings: [],
      sibling_index: 0,
    };
    const [block] = groupPath([user]);
    expect(block.kind).toBe("user");
    expect(extractImageRefs((block as { node: PathNode }).node.payload)).toEqual([{ artifact_id: "a9" }]);
  });
});
