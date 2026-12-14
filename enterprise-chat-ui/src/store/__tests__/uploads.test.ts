import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { uploadFiles } from "@/store/actions";
import { emptyRt, getState, rt, setState } from "@/store/store";

const SID = "s1";
// Non-upload calls (the trailing tree refresh) get a 503, which refreshTree swallows silently.
let responder: (url: string, method: string) => { status: number; body: unknown };

beforeEach(() => {
  vi.useFakeTimers();
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string, init: RequestInit = {}) => {
      const r = responder(url, init.method ?? "GET");
      return new Response(JSON.stringify(r.body), { status: r.status, headers: { "content-type": "application/json" } });
    }),
  );
  setState({ activeSid: SID, per: { [SID]: emptyRt() }, toasts: [], me: null });
});
afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

const uploadOk = (body: Record<string, unknown>) => (url: string, method: string) =>
  method === "POST" && url.endsWith("/uploads") ? { status: 201, body } : { status: 503, body: { detail: "n/a" } };

describe("uploadFiles stores v0.3.0 lane metadata", () => {
  it("image lane: dimensions + display artifact", async () => {
    responder = uploadOk({
      artifact_id: "a1",
      virtual_path: "/uploads/chart.png",
      filename: "chart.png",
      content_type: "image/png",
      size_bytes: 3,
      status: "ready",
      route: "direct",
      lane: "image",
      display_artifact_id: "a1-disp",
      orig_width: 1568,
      orig_height: 882,
      disp_width: 784,
      disp_height: 441,
    });
    await uploadFiles([new File(["png"], "chart.png", { type: "image/png" })]);
    const [a] = rt(SID).attachments;
    expect(a).toMatchObject({ id: "a1", status: "ready", contentType: "image/png" });
    expect(a.meta).toMatchObject({ lane: "image", display_artifact_id: "a1-disp", orig_width: 1568, orig_height: 882 });
  });

  it("document lane: pages + scanned pages", async () => {
    responder = uploadOk({
      artifact_id: "d1",
      virtual_path: "/uploads/r.pdf",
      filename: "r.pdf",
      content_type: "application/pdf",
      size_bytes: 3,
      status: "ready",
      route: "docling",
      lane: "document",
      pages: 7,
      scanned_pages: [1, 4],
    });
    await uploadFiles([new File(["%PDF"], "r.pdf", { type: "application/pdf" })]);
    const [a] = rt(SID).attachments;
    expect(a.pages).toBe(7);
    expect(a.meta).toMatchObject({ lane: "document", pages: 7, scanned_pages: [1, 4] });
  });

  it("legacy server without lane: lane inferred from filename", async () => {
    responder = uploadOk({ artifact_id: "t1", virtual_path: "/u/x.csv", filename: "x.csv", content_type: "text/csv", size_bytes: 1, status: "ready", route: "direct" });
    await uploadFiles([new File(["a,b"], "x.csv")]);
    expect(rt(SID).attachments[0].meta?.lane).toBe("tabular");
  });

  it("400 rejection (password-protected PDF) marks the chip failed and toasts clearly", async () => {
    responder = (url, method) =>
      method === "POST" && url.endsWith("/uploads")
        ? { status: 400, body: { detail: "PDF is password-protected" } }
        : { status: 503, body: {} };
    await uploadFiles([new File(["%PDF"], "locked.pdf")]);
    const [a] = rt(SID).attachments;
    expect(a).toMatchObject({ status: "failed", error: "PDF is password-protected", errorStatus: 400 });
    expect(getState().toasts.at(-1)).toMatchObject({ kind: "error", text: "locked.pdf was rejected: PDF is password-protected" });
  });
});
