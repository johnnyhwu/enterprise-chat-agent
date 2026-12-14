"""Deterministic demo "brain" for ``LLM_MODE=mock`` (local demo, CI, load tests).

``DemoScenarioRouter`` is a ``MockLLMAdapter`` rule: it reads the request exactly like a
real model would (system prompt, tool list, conversation) and plays realistic multi-step
scenarios end to end, so every platform feature can be exercised without a GPU:

==================  ==========================================================  =======
User intent         Tool plan                                                   Output
==================  ==========================================================  =======
chart / plot        load_skill("ag-chart") → exec (python prints options JSON)  ag-chart block
table / grid        load_skill("ag-grid")                                       ag-grid block
uploaded file       list_files("/uploads") → read_file(path)                    file summary
policy / document   search_tkms(query)                                          cited answer
finance / HR / ops  call_agent(agent, query)                                    agent summary
anything else       —                                                           built-in echo
==================  ==========================================================  =======

Skills/agents/tools are used only when they are actually offered in the request (i.e.
the caller's AAA grants allow them), so AAA filtering is visible in demo behaviour too.
Prompt-injection inputs never reach this router: the input guardrail blocks them first.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Sequence
from typing import Any

from agent_harness.adapters.outbound.pydantic_ai_llm import MockTurn
from agent_harness.domain.llm import ImagePart, LLMMessage, LLMRequest, MessageRole
from agent_harness.domain.session import ToolCallRecord

__all__ = ["DemoScenarioRouter", "demo_chart_options", "demo_grid_options"]

CHART_WORDS = ("chart", "plot", "graph", "visuali", "圖表", "畫圖", "趨勢圖")
GRID_WORDS = ("table", "grid", "spreadsheet", "表格")
FILE_WORDS = ("upload", "attached", "attachment", "my file", "the file", "csv", "檔案", "附件")
DOC_WORDS = (
    "policy",
    "policies",
    "guideline",
    "handbook",
    "procedure",
    "runbook",
    "how do i",
    "how to",
    "vpn",
    "reimburse",
    "tkms",
    "規定",
    "政策",
    "辦法",
    "流程",
    "文件",
)
AGENT_WORDS: dict[str, tuple[str, ...]] = {
    "finance_agent": ("finance", "revenue", "budget", "expense", "profit", "財務", "營收", "預算"),
    "hr_agent": ("headcount", "attrition", "hiring", " hr ", "人資", "離職", "人力"),
    "ops_agent": ("incident", "uptime", "mttr", "outage", "維運", "事故"),
}
_ATTACHED_RE = re.compile(r"Attached file: (/uploads/[^\s\]]+)")
_UPLOAD_PATH_RE = re.compile(r"^(/uploads/\S+)\t", re.MULTILINE)
_TKMS_BLOCK_RE = re.compile(r"^\[(\d+)\] (.+?) \(section \d+\) — \S+\n(.+?)$", re.MULTILINE)
_STDOUT_RE = re.compile(r"--- stdout ---\n(.*?)(?:\n--- |\Z)", re.DOTALL)
_HITL_PREFIX = "[Answer to your question]"
ZOOM_WORDS = ("zoom", "detail", "inspect", "crop", "放大", "細節")

REGIONS = ("North", "Central", "South", "Overseas")
QUARTERLY_REVENUE = (
    {"quarter": "Q1", "North": 120, "Central": 95, "South": 88, "Overseas": 60},
    {"quarter": "Q2", "North": 132, "Central": 101, "South": 92, "Overseas": 71},
    {"quarter": "Q3", "North": 141, "Central": 108, "South": 97, "Overseas": 83},
    {"quarter": "Q4", "North": 158, "Central": 117, "South": 104, "Overseas": 95},
)


def demo_chart_options(title: str = "Revenue by region, 2026") -> dict[str, Any]:
    """AG Charts options following skills/ag-chart/SKILL.md (stacked bar)."""
    return {
        "title": {"text": title},
        "subtitle": {"text": "M TWD"},
        "data": [dict(r) for r in QUARTERLY_REVENUE],
        "series": [
            {"type": "bar", "xKey": "quarter", "yKey": r, "yName": r, "stacked": True}
            for r in REGIONS
        ],
        "axes": [
            {"type": "category", "position": "bottom", "title": {"text": "Quarter"}},
            {"type": "number", "position": "left", "title": {"text": "M TWD"}},
        ],
        "legend": {"enabled": True, "position": "bottom"},
        "footnote": {"text": "Source: demo finance dataset"},
    }


def demo_grid_options() -> dict[str, Any]:
    """AG Grid options following skills/ag-grid/SKILL.md."""
    rows = [
        {
            "quarter": r["quarter"],
            **{k.lower(): r[k] for k in REGIONS},
            "total": sum(r[k] for k in REGIONS),
        }
        for r in QUARTERLY_REVENUE
    ]
    columns = [{"field": "quarter", "headerName": "Quarter", "pinned": "left"}]
    columns += [
        {
            "field": k.lower(),
            "headerName": k,
            "type": "numericColumn",
            "filter": "agNumberColumnFilter",
            "valueFormatterPreset": "thousands",
        }
        for k in (*REGIONS, "Total")
    ]
    return {
        "columnDefs": columns,
        "rowData": rows,
        "defaultColDef": {"sortable": True, "filter": True, "resizable": True},
        "domLayout": "autoHeight",
    }


CHART_CODE = (
    "import json, os\n"
    "rows = {rows}\n"
    "options = {options}\n"
    "os.makedirs('outputs', exist_ok=True)\n"
    "with open('outputs/revenue_by_region.chart.json', 'w') as f:\n"
    "    json.dump(options, f, ensure_ascii=False)\n"
    "print(json.dumps(options, ensure_ascii=False))\n"
)


def _contains(text: str, words: Sequence[str]) -> bool:
    padded = f" {text} "
    return any(w in padded for w in words)


class DemoScenarioRouter:
    """``MockRule``: returns the next scripted step, or ``None`` to defer to built-ins."""

    def __call__(self, request: LLMRequest) -> MockTurn | None:
        if not request.allow_tool_calls or not request.messages:
            return None
        msgs = request.messages
        q_index = next(
            (
                i
                for i in range(len(msgs) - 1, -1, -1)
                if msgs[i].role is MessageRole.USER and not msgs[i].content.startswith(_HITL_PREFIX)
            ),
            None,
        )
        if q_index is None:
            return None
        question = msgs[q_index].content
        lowered = question.lower()
        results = [m for m in msgs[q_index + 1 :] if m.role is MessageRole.TOOL]
        called = {m.name for m in results}
        tools = {self._tool_name(t) for t in request.tools}
        system = msgs[0].content if msgs[0].role is MessageRole.SYSTEM else ""
        step = _Step(question, msgs, results, called, tools, system)

        if msgs[q_index].images:
            return self._vision(step, msgs[q_index].images, lowered)
        if _contains(lowered, CHART_WORDS):
            return self._chart(step)
        if _contains(lowered, GRID_WORDS):
            return self._grid(step)
        if _ATTACHED_RE.search(question) or _contains(lowered, FILE_WORDS):
            return self._file(step)
        if _contains(lowered, DOC_WORDS) and "search_tkms" in tools:
            return self._docs(step)
        agent = next((a for a, ws in AGENT_WORDS.items() if _contains(lowered, ws)), None)
        if agent is not None and "call_agent" in tools:
            return self._agent(step, agent)
        if results:
            last = results[-1]
            return MockTurn(text=f"Based on {last.name}: {last.content[:800]}")
        return None

    # ------------------------------------------------------------------ scenarios
    def _chart(self, s: _Step) -> MockTurn:
        if "load_skill" in s.tools and "- ag-chart:" in s.system and "load_skill" not in s.called:
            return s.call("load_skill", "Charts need the ag-chart contract first.", name="ag-chart")
        options = demo_chart_options()
        if "exec" in s.tools and "exec" not in s.called:
            code = CHART_CODE.format(rows=list(QUARTERLY_REVENUE), options=repr(options))
            return s.call("exec", "Building the chart options in the sandbox.", code=code)
        produced = _chart_from_exec(s.results)
        note = ""
        if produced is None:
            produced = options
            note = "\n\n_(The sandbox was unavailable, so the chart was built directly.)_"
        return MockTurn(
            text=(
                "Revenue grew every quarter in all four regions; North leads and Overseas "
                "grew fastest.\n\n```ag-chart\n"
                + json.dumps(produced, ensure_ascii=False)
                + "\n```"
                + note
            ),
            reasoning="The chart JSON follows the ag-chart skill contract.",
        )

    def _grid(self, s: _Step) -> MockTurn:
        if "load_skill" in s.tools and "- ag-grid:" in s.system and "load_skill" not in s.called:
            return s.call("load_skill", "Tables need the ag-grid contract.", name="ag-grid")
        return MockTurn(
            text="Quarterly revenue by region (M TWD), demo finance dataset:\n\n```ag-grid\n"
            + json.dumps(demo_grid_options(), ensure_ascii=False)
            + "\n```",
            reasoning="Rendering an ag-grid table.",
        )

    def _file(self, s: _Step) -> MockTurn:
        attached = _ATTACHED_RE.search(s.question)
        path = attached.group(1) if attached else None
        if path is None and "list_files" in s.called:
            listing = next((r.content for r in s.results if r.name == "list_files"), "")
            found = _UPLOAD_PATH_RE.search(listing)
            path = found.group(1) if found else None
        if path is None and "list_files" not in s.called and "list_files" in s.tools:
            return s.call("list_files", "Looking for the uploaded file.", path="/uploads")
        if path is None:
            return MockTurn(text="I could not find an uploaded file in this session.")
        if "read_file" not in s.called and "read_file" in s.tools:
            return s.call("read_file", f"Reading {path}.", path=path)
        content = next((r.content for r in s.results if r.name == "read_file"), "")
        return MockTurn(text=_summarize_file(path, content), reasoning="Summarising the file.")

    def _vision(self, s: _Step, images: Sequence[ImagePart], lowered: str) -> MockTurn:
        """Deterministic multimodal flow: optionally zoom with inspect_image, then answer
        with what was actually received (names, sizes, hydrated bytes)."""
        if (
            _contains(lowered, ZOOM_WORDS)
            and "inspect_image" in s.tools
            and "inspect_image" not in s.called
        ):
            first = images[0]
            w, h = first.orig_width, first.orig_height
            region = [0, 0, max(4, w // 2), max(4, h // 2)] if w >= 8 and h >= 8 else None
            args: dict[str, Any] = {"path": first.virtual_path or first.filename}
            if region is not None:
                args["region"] = region
            return s.call("inspect_image", "Zooming into the image for detail.", **args)
        lines = [f"I can see {len(images)} attached image(s):"]
        for img in images:
            dims = f"{img.orig_width}x{img.orig_height}" if img.orig_width else "unknown size"
            loaded = f", {len(img.data)} bytes received" if img.data else ""
            lines.append(f"- {img.filename or img.label} ({dims}, {img.media_type}{loaded})")
        for r in s.results:
            if r.name == "inspect_image":
                lines.append(f"Zoomed view: {r.content[:300]} ({len(r.images)} tool image(s))")
        return MockTurn(text="\n".join(lines), reasoning="Describing the attached image(s).")

    def _docs(self, s: _Step) -> MockTurn:
        if "search_tkms" not in s.called:
            return s.call("search_tkms", "This is a policy question.", query=s.question[:500])
        content = next((r.content for r in s.results if r.name == "search_tkms"), "")
        blocks = _TKMS_BLOCK_RE.findall(content)
        if not blocks:
            return MockTurn(text="I could not find this in the company knowledge base (TKMS).")
        paragraphs = [f"According to {title}: {excerpt}" for _n, title, excerpt in blocks[:3]]
        return MockTurn(
            text="\n\n".join(paragraphs), reasoning="Answering from the retrieved passages."
        )

    def _agent(self, s: _Step, agent: str) -> MockTurn:
        if "call_agent" not in s.called:
            return s.call(
                "call_agent", f"{agent} owns this data.", agent_name=agent, query=s.question
            )
        result = next(r for r in s.results if r.name == "call_agent")
        if result.content.startswith("Error"):
            return MockTurn(text=f"I could not get this from {agent}: {result.content[7:]}")
        body = result.content.removeprefix(f"[{agent}] ").strip()
        return MockTurn(
            text=f"Here is what {agent} reported:\n\n{body}",
            reasoning="Relaying the domain agent's result.",
        )

    @staticmethod
    def _tool_name(tool: Any) -> str:
        spec = tool.get("function", tool) if tool.get("type") == "function" else tool
        return str(spec.get("name", ""))


class _Step:
    def __init__(
        self,
        question: str,
        messages: Sequence[LLMMessage],
        results: list[LLMMessage],
        called: set[str | None],
        tools: set[str],
        system: str,
    ) -> None:
        self.question = question
        self.messages = messages
        self.results = results
        self.called = called
        self.tools = tools
        self.system = system

    def call(self, tool: str, reasoning: str, /, **arguments: Any) -> MockTurn:
        digest = hashlib.sha256(
            f"{self.question}\x00{len(self.messages)}\x00{tool}".encode()
        ).hexdigest()[:16]
        return MockTurn(
            reasoning=reasoning, tool_calls=(ToolCallRecord(f"call_{digest}", tool, arguments),)
        )


def _chart_from_exec(results: Sequence[LLMMessage]) -> dict[str, Any] | None:
    for r in reversed(results):
        if r.name != "exec" or not r.content.startswith("exit_code: 0"):
            continue
        match = _STDOUT_RE.search(r.content)
        if match is None:
            continue
        try:
            parsed = json.loads(match.group(1).strip().splitlines()[-1])
        except (ValueError, IndexError):
            continue
        if isinstance(parsed, dict) and "series" in parsed:
            return parsed
    return None


def _summarize_file(path: str, content: str) -> str:
    if content.startswith("Error"):
        return f"I could not read {path}: {content[7:]}"
    lines = [ln for ln in content.splitlines() if ln.strip()]
    if path.lower().endswith(".csv") and lines:
        header = [h.strip() for h in lines[0].split(",")]
        preview = "\n".join(lines[1:4])
        return (
            f"{path} is a CSV with {len(lines) - 1} data rows and {len(header)} columns "
            f"({', '.join(header)}).\n\nFirst rows:\n{preview}"
        )
    preview = "\n".join(lines[:5])
    return f"{path} has {len(lines)} non-empty lines. It begins with:\n\n{preview}"
