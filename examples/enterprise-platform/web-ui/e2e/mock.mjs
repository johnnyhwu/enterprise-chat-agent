import { chromium } from "playwright";
const BASE = process.env.BASE ?? "http://enterprise-chat-ui";
const OUT = process.env.OUT ?? "/work/shots";
const errors = [];
const now = new Date().toISOString();
const iso = (ms) => new Date(Date.parse(now) + ms).toISOString();

const sess = (id, title, status, running, turn) => ({ id, title, status, is_running: running, active_leaf_id: "n1", active_turn_id: turn, revision: 1, created_at: now, updated_at: now });
const S1 = sess("mock-1", "Q3 finance variance review", "waiting_hitl", false, "t1");
const S2 = sess("mock-2", "Draft ops incident summary", "running", true, "t2");
let hitlAnswered = false;

const ev = (sid, turn, type, payload, ms, extra = {}) => ({ event_type: type, session_id: sid, turn_id: turn, payload, request_id: extra.req ?? null, created_at: iso(ms) });
const grid = '```ag-grid\n{"title":"Revenue variance by quarter","columnDefs":[{"field":"quarter","headerName":"Quarter"},{"field":"budget","headerName":"Budget"},{"field":"actual","headerName":"Actual"},{"field":"variance","headerName":"Variance %"}],"rowData":[{"quarter":"Q1","budget":410,"actual":363,"variance":-11.5},{"quarter":"Q2","budget":400,"actual":396,"variance":-1},{"quarter":"Q3","budget":420,"actual":429,"variance":2.1},{"quarter":"Q4","budget":450,"actual":474,"variance":5.3}]}\n```';
const code = "```python\nimport pandas as pd\ndf = pd.read_csv('revenue.csv')\nprint(df.groupby('quarter').sum())\n```";
const streams = {
  "mock-1": [
    ev("mock-1", "t1", "thinking", { delta: "The user wants variance analysis. Delegate to finance_agent, then confirm format." }, 0),
    ev("mock-1", "t1", "tool_status", { tool_call_id: "c1", tool_name: "load_skill", status: "started" }, 100),
    ev("mock-1", "t1", "tool_status", { tool_call_id: "c1", tool_name: "load_skill", status: "completed" }, 160),
    ev("mock-1", "t1", "tool_status", { tool_call_id: "c2", tool_name: "call_agent", status: "started" }, 200),
    ev("mock-1", "t1", "domain_thinking", { agent: "finance_agent", text: "[finance_agent] Loading GL extracts for FY2026 Q1–Q4…" }, 300, { req: "r1" }),
    ev("mock-1", "t1", "domain_thinking", { agent: "finance_agent", text: "[finance_agent] Joining budget plan v3 with actuals; 4 quarters, 4 regions." }, 600, { req: "r1" }),
    ev("mock-1", "t1", "domain_thinking", { agent: "finance_agent", text: "[finance_agent] Q1 under budget by 11.5% (North delayed contracts)." }, 900, { req: "r1" }),
    ev("mock-1", "t1", "tool_status", { tool_call_id: "c2", tool_name: "call_agent", status: "completed" }, 2350),
    ev("mock-1", "t1", "tool_status", { tool_call_id: "c3", tool_name: "exec", status: "started" }, 2400),
    ev("mock-1", "t1", "tool_status", { tool_call_id: "c3", tool_name: "exec", status: "error" }, 2900),
    ev("mock-1", "t1", "text_delta", { delta: "## Variance summary\n\nRevenue finished **5.3% above budget** in Q4 after a weak Q1 [1].\n\n" + grid + "\n\nReproduce locally:\n\n" + code + "\n" }, 3000),
    ev("mock-1", "t1", "citation", { citations: [{ number: 1, source_type: "domain_agent", source_title: "finance_agent · GL FY2026", source_locator: "a2a://finance_agent/r1", excerpt: "Q1 actual 363 vs budget 410 (−11.5%)." }] }, 3050),
    ev("mock-1", "t1", "hitl_prompt", { question: "Should I format the final report as a board-ready PDF summary?", options: ["Yes, board-ready PDF"], allow_free_text: true, tool_call_id: "c4" }, 3100),
    ev("mock-1", "t1", "done", { outcome: "waiting_hitl" }, 3150),
  ],
  "mock-2": [
    ev("mock-2", "t2", "thinking", { delta: "Gathering incident timeline…" }, 0),
    ev("mock-2", "t2", "tool_status", { tool_call_id: "d1", tool_name: "search_tkms", status: "started" }, 50),
    ev("mock-2", "t2", "text_delta", { delta: "Incident INC-2291 began at 02:14 UTC when the payments queue backed up. Mitigation steps so far:\n\n- Scaled consumers from 4 → 12\n- Paused" }, 300),
  ],
};
streams["mock-1"].forEach((e, i) => (e.event_id = `100-${i}`));
streams["mock-2"].forEach((e, i) => (e.event_id = `200-${i}`));
const after = () => [
  ev("mock-1", "t1", "text_delta", { delta: "\n\nGreat — the board-ready PDF has been queued for generation." }, 6000),
  ev("mock-1", "t1", "done", { outcome: "completed", model: "claude-opus-5-5", usage: { input_tokens: 18432, output_tokens: 1290 } }, 9400),
].map((e, i) => ({ ...e, event_id: `300-${i}` }));

const userNode = (sid, id, text, turn) => ({ id, parent_id: null, branch_id: "b1", node_type: "user", payload: { text, turn_id: turn }, created_at: now, siblings: [{ node_id: id, branch_id: "b1" }], sibling_index: 0 });
const tree = (s, text, turn) => ({ session: s, branches: [{ branch_id: "b1", fork_node_id: null, head_node_id: "n1", leaf_node_id: "n1", node_count: 1, is_active: true }], active_path: [userNode(s.id, "n1", text, turn)], node_count: 1, completed_turn_ids: [] });

const browser = await chromium.launch();
const c = await browser.newContext({ viewport: { width: 1440, height: 1000 } });
await c.addInitScript(() => { localStorage.setItem("enterprise-chat.theme", "light"); sessionStorage.setItem("enterprise-chat.activeSid", "mock-1"); });
const p = await c.newPage();
p.on("console", (m) => m.type() === "error" && !m.text().includes("EventSource") && errors.push(`[console] ${m.text()}`));
p.on("pageerror", (e) => errors.push(`[pageerror] ${e.message}`));

const json = (route, body, status = 200) => route.fulfill({ status, contentType: "application/json", body: JSON.stringify(body) });
await p.route("**/api/v1/**", async (route) => {
  const url = new URL(route.request().url());
  const path = url.pathname.replace("/api/v1", "");
  const method = route.request().method();
  if (path === "/me") return json(route, { user_id: "alice", display_name: "Alice Chen", department: "Platform Engineering", roles: ["employee"], persona: "full_access", persona_title: "Full Access", capabilities: { domain_agents: [{ name: "finance_agent", description: "" }], skills: ["finance-reporting"], mcp_tools: ["search_tkms"], scopes: [] }, limits: { max_active_turns: 5, max_upload_bytes: 26214400 }, dispatch_mode: "http" });
  if (path.startsWith("/sessions") && path.split("/").length === 2 && method === "GET") return json(route, { sessions: [hitlAnswered ? { ...S1, status: "idle" } : S1, S2] });
  const m = path.match(/^\/sessions\/([^/]+)(\/.*)?$/);
  if (!m) return json(route, { detail: "not mocked" }, 404);
  const [, sid, rest = ""] = m;
  if (rest === "/nodes") return json(route, sid === "mock-1" ? tree(hitlAnswered ? { ...S1, status: "running", is_running: true } : S1, "Review Q1–Q4 revenue variance against budget and prepare a report", "t1") : tree(S2, "Draft a summary of tonight's payments incident", "t2"));
  if (rest === "/queue") return json(route, { items: sid === "mock-1" ? [{ id: "q1", session_id: sid, content: "Also break it down by region", injection_mode: "next_iter", status: "queued", attachment_ids: [], consumed_by_turn_id: null, created_at: now, updated_at: now }, { id: "q2", session_id: sid, content: "Then email the summary to finance leads", injection_mode: "after_turn", status: "queued", attachment_ids: [], consumed_by_turn_id: null, created_at: now, updated_at: now }] : [] });
  if (rest.startsWith("/hitl/")) { hitlAnswered = true; streams["mock-1"].push(...after()); return json(route, { status: "accepted" }, 202); }
  if (rest === "/artifacts") return json(route, { artifacts: [], branch_ids: ["b1"] });
  if (rest === "/stream") {
    const last = route.request().headers()["last-event-id"] || url.searchParams.get("last_event_id");
    const all = streams[sid] ?? [];
    const idx = last ? all.findIndex((e) => e.event_id === last) + 1 : 0;
    const body = "retry: 500\n\n" + all.slice(idx).map((e) => `id: ${e.event_id}\ndata: ${JSON.stringify(e)}\n\n`).join("");
    return route.fulfill({ status: 200, headers: { "content-type": "text/event-stream", "cache-control": "no-cache" }, body });
  }
  return json(route, {});
});
await p.route("**/health", (r) => json(r, { status: "ok", version: "0.1.0", dispatch_mode: "http", storage: "postgres" }));

const step = async (name, fn) => { try { await fn(); console.log("PASS", name); } catch (e) { console.log("FAIL", name, e.message.split("\n")[0]); errors.push(name); } };
await step("A2A card + tools + grid + code + HITL + queue dock render", async () => {
  await p.goto(BASE);
  await p.waitForSelector("text=Delegated to finance_agent", { timeout: 15000 });
  await p.waitForSelector("text=Bypassed Main Context");
  await p.waitForSelector('[data-testid="hitl-card"]');
  await p.waitForSelector("text=Revenue variance by quarter");
  await p.waitForSelector("text=2 queued messages");
  await p.waitForSelector(".code-block .code-lang:text('python')");
  await p.waitForSelector("text=finance_agent · GL FY2026");
  const dur = await p.locator("button:has-text('call_agent')").innerText();
  if (!/2\.\ds/.test(dur)) throw new Error("no tool duration: " + dur);
  await p.click("th button:has-text('Variance %')"); await p.click("th button:has-text('Variance %')");
  await p.screenshot({ path: `${OUT}/m1-hitl-light.png`, fullPage: false });
});
await step("HITL approve → resumes → footer shows model + tokens", async () => {
  await p.click('[data-testid="hitl-card"] .btn-primary');
  await p.waitForSelector("text=board-ready PDF has been queued", { timeout: 15000 });
  await p.waitForSelector("text=claude-opus-5-5", { timeout: 15000 });
  await p.waitForSelector("text=18,432 in / 1,290 out");
  await p.screenshot({ path: `${OUT}/m2-after-hitl.png` });
});
await step("running session: pulse + stop + queue modes + steer", async () => {
  await p.click("nav button:has-text('Draft ops incident summary')");
  await p.waitForSelector('button[aria-label="Stop generating"]', { timeout: 10000 });
  await p.fill('textarea[aria-label="Message"]', "Focus on customer impact");
  await p.waitForSelector("button:has-text('Steer')");
  await p.waitForSelector("text=After turn");
  await p.waitForTimeout(2500);
  const op = await p.evaluate(() => getComputedStyle(document.querySelector(".animate-fadeIn")).opacity);
  if (op !== "1") throw new Error("message list stuck in fade (remount loop?) opacity=" + op);
  await p.screenshot({ path: `${OUT}/m3-running.png` });
});
await step("switch back resumes with Last-Event-ID (no duplicate text)", async () => {
  await p.click("nav button:has-text('Q3 finance variance review')");
  await p.waitForTimeout(1500);
  const n = await p.locator("text=board-ready PDF has been queued").count();
  if (n !== 1) throw new Error(`expected 1 copy, got ${n}`);
});
console.log("\nERRORS:", errors.length ? "\n" + errors.join("\n") : "none");
await browser.close();
