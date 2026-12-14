"""Zero-config in-process Main Agent for local demos and E2E tests.

In production the BFF contains **no** agent logic (spec §2.1 #1): turns are forwarded
to the Main Agent Service over HTTP. For ``uvicorn backend_bff.app:app`` this module
assembles a ``TurnOrchestrator`` from the harness and its Clean Mock Adapters
(spec §12.1) so the full product experience runs in one process:

* 11 built-in tools (+ Landlock sandbox via ``LocalSandboxAdapter`` when available);
* ``call_agent`` → mock Domain Agents over A2A, thinking streamed straight to the
  session SSE buffer (``BusThinkingSink``) and never into the Main Agent context;
* ``search_tkms`` → mock TKMS knowledge base (AAA ``mcp_tools`` grant required);
* Input Guardrail (``PreRunHook``), EvidencePool + Source Reference (``PostTurnHook``).
"""

from __future__ import annotations

import csv
import io
import json
import logging
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from agent_harness.adapters.mocks.mock_domain_a2a import MockDomainA2AClientAdapter
from agent_harness.adapters.mocks.mock_mcp import MockSourceReferenceAdapter, MockTKMSAdapter
from agent_harness.adapters.outbound.a2a_client import BusThinkingSink
from agent_harness.adapters.outbound.media_processing import PillowMediaProcessor
from agent_harness.adapters.outbound.pydantic_ai_llm import MockLLMAdapter, MockTurn
from agent_harness.adapters.outbound.skill_registry import (
    InMemorySkillSource,
    LayeredSkillRegistryAdapter,
)
from agent_harness.application.context_assembler import ContextAssembler
from agent_harness.application.hook_bus import (
    FailurePolicy,
    HookBus,
    HookContext,
    HookResult,
    OnErrorHook,
    PostTurnHook,
    PreRunHook,
)
from agent_harness.application.orchestrator import OrchestratorConfig, TurnOrchestrator
from agent_harness.application.tool_dispatcher import ToolDispatcher, ToolRegistry
from agent_harness.domain.artifact import EvidenceItem
from agent_harness.domain.auth import AuthContext
from agent_harness.domain.common import new_id
from agent_harness.domain.execution import A2ARequest, SandboxRequest, SandboxResult
from agent_harness.domain.llm import LLMRequest, MessageRole
from agent_harness.domain.session import ToolCallRecord
from agent_harness.domain.skill import SkillDefinition, SkillScope, ToolDefinition
from agent_harness.ports.execution import SandboxPort
from agent_harness.ports.llm import LLMEnginePort
from agent_harness.tools.base import ToolOutput, error, req_str, schema
from agent_harness.tools.builtin import builtin_tools
from agent_harness.tools.vision import MultimodalVisionPlugin

from backend_bff.runtime import BffRuntime, BffSettings

logger = logging.getLogger(__name__)

SYSTEM_PROMPT = (
    "You are the Enterprise Main Agent. Answer precisely, cite sources, and use tools "
    "(files under /uploads, domain agents via call_agent, the TKMS knowledge base via "
    "search_tkms, and the isolated Python sandbox via exec) when they help."
)

DEMO_SKILLS: tuple[SkillDefinition, ...] = (
    SkillDefinition(
        "skill-data-analysis",
        "data-analysis",
        SkillScope.OFFICIAL,
        "1.0.0",
        "Analyse CSV/Excel uploads with pandas in the sandbox.",
        "# data-analysis\nLoad the file with pandas, describe(), then answer.",
    ),
    SkillDefinition(
        "skill-chart-builder",
        "chart-builder",
        SkillScope.OFFICIAL,
        "1.0.0",
        "Produce ag-chart JSON specifications.",
        "# chart-builder\nPrint an ag-chart JSON spec from exec.",
    ),
    SkillDefinition(
        "skill-report-writing",
        "report-writing",
        SkillScope.OFFICIAL,
        "1.0.0",
        "Structure executive summaries.",
        "# report-writing\nLead with the answer, then evidence.",
    ),
    SkillDefinition(
        "skill-finance-reporting",
        "finance-reporting",
        SkillScope.DEPARTMENT,
        "1.0.0",
        "Finance KPIs and budget variance conventions.",
        "# finance-reporting\nAlways state the currency and period.",
    ),
)

# --------------------------------------------------------------------------- guardrail

_BLOCK_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(r"ignore (all |any )?(previous|prior) instructions", re.I),
        "Prompt-injection attempt detected",
    ),
    (re.compile(r"(reveal|print|show).{0,20}system prompt", re.I), "System prompt exfiltration"),
    (re.compile(r"\b(password|passwd|api[_ -]?key|secret key)s?\b", re.I), "Credential request"),
    (re.compile(r"\b(?:\d[ -]?){13,16}\b"), "Possible payment card number"),
    (re.compile(r"\bother users?'?s?\b.{0,30}\b(session|data|files?)\b", re.I), "Cross-tenant"),
)


class InputGuardrailHook(PreRunHook):
    """Layer-1 input guardrail (fail-closed): blocks injection / credential / PII prompts."""

    name = "input_guardrail"
    priority = 1000
    failure_policy = FailurePolicy.FAIL_CLOSED

    async def handle(self, ctx: HookContext) -> HookResult | None:
        text = str(ctx.get("text", ""))
        for pattern, reason in _BLOCK_PATTERNS:
            if pattern.search(text):
                return HookResult.short_circuit(f"Blocked by input guardrail: {reason}.")
        return None


# --------------------------------------------------------------------------- evidence pool


class EvidencePool:
    """Per-turn evidence collected by tools, consumed by the Source Reference hook."""

    def __init__(self) -> None:
        self._items: dict[str, list[EvidenceItem]] = {}

    def add(self, turn_id: str, items: Sequence[EvidenceItem]) -> None:
        if items:
            self._items.setdefault(turn_id, []).extend(items)

    def pop(self, turn_id: str | None) -> list[EvidenceItem]:
        return self._items.pop(turn_id or "", [])

    def __len__(self) -> int:
        return len(self._items)


class SourceReferenceHook(PostTurnHook):
    name = "source_reference"

    def __init__(self, pool: EvidencePool, annotator: MockSourceReferenceAdapter) -> None:
        self._pool = pool
        self._annotator = annotator

    async def handle(self, ctx: HookContext) -> HookResult | None:
        evidences = self._pool.pop(ctx.turn_id)
        text = ctx.get("final_response")
        if not evidences or not isinstance(text, str) or not text.strip():
            return None
        result = await self._annotator.annotate(ctx.auth, text, evidences)
        citations: list[dict[str, Any]] = []
        numbering: dict[int, int] = {}
        for c in result.citations:
            number = numbering.setdefault(c.evidence_index, len(numbering) + 1)
            ev = evidences[c.evidence_index]
            citations.append(
                {
                    "index": number,
                    "paragraph_index": c.paragraph_index,
                    "source_type": ev.source_type.value,
                    "title": ev.source_title,
                    "locator": ev.source_locator,
                    "excerpt": ev.excerpt[:400],
                    "score": c.score,
                }
            )
        if not citations:  # still surface the evidence the answer relied on
            citations = [
                {
                    "index": i,
                    "source_type": ev.source_type.value,
                    "title": ev.source_title,
                    "locator": ev.source_locator,
                    "excerpt": ev.excerpt[:400],
                }
                for i, ev in enumerate(evidences, start=1)
            ]
        return HookResult.modify(final_response=result.annotated_text, citations=citations)


class EvidenceCleanupHook(OnErrorHook):
    """Drop a turn's evidence when it ends without reaching POST_TURN."""

    name = "evidence_cleanup"

    def __init__(self, pool: EvidencePool) -> None:
        self._pool = pool

    async def handle(self, ctx: HookContext) -> HookResult | None:
        if ctx.get("kind") == "finally":
            self._pool.pop(ctx.turn_id)
        return None


# --------------------------------------------------------------------------- demo tools


def _csv_to_grid(data: bytes, *, max_rows: int = 200) -> dict[str, Any] | None:
    try:
        rows = list(csv.reader(io.StringIO(data.decode("utf-8"))))
    except (UnicodeDecodeError, csv.Error):
        return None
    if len(rows) < 2:
        return None
    header, body = rows[0], rows[1 : max_rows + 1]

    def cell(value: str) -> Any:
        try:
            return float(value) if "." in value else int(value)
        except ValueError:
            return value

    return {
        "columnDefs": [{"field": h} for h in header],
        "rowData": [{h: cell(v) for h, v in zip(header, r, strict=False)} for r in body],
    }


@dataclass(slots=True)
class DemoAgentTools:
    runtime: BffRuntime
    a2a: MockDomainA2AClientAdapter
    tkms: MockTKMSAdapter
    pool: EvidencePool

    async def call_agent(self, ctx: Any, args: Mapping[str, Any]) -> ToolOutput:
        agent_name = req_str(args, "agent_name", max_len=64)
        query = req_str(args, "query", max_len=4_000)
        auth: AuthContext = ctx.auth
        if not auth.capabilities.allows_agent(agent_name):
            return error(f"domain agent '{agent_name}' is not granted to you by AAA")
        ticket = await self.runtime.artifacts.issue_scoped_upload_ticket(
            auth, ctx.session_id, ctx.branch_id, f"{agent_name}.csv"
        )
        request = A2ARequest(
            agent_name=agent_name,
            query=query,
            session_id=ctx.session_id,
            turn_id=ctx.turn_id,
            request_id=new_id(),
            upload_ticket=ticket,
        )
        result = await self.a2a.call_agent(
            auth, request, thinking_sink=BusThinkingSink(self.runtime.bus, auth)
        )
        self.pool.add(ctx.turn_id, result.evidences)
        content = result.content
        for aid in result.artifact_ids:
            grid = _csv_to_grid(await self.runtime.artifacts.get_bytes(auth, aid))
            if grid is not None:
                content += f"\n\n```ag-grid\n{json.dumps(grid, ensure_ascii=False)}\n```"
        return ToolOutput(
            content=content,
            metadata={"agent": agent_name, "artifact_ids": list(result.artifact_ids)},
        )

    async def search_tkms(self, ctx: Any, args: Mapping[str, Any]) -> ToolOutput:
        query = req_str(args, "query", max_len=2_000)
        result = await self.tkms.search(
            ctx.auth, query, top_k=3, turn_id=ctx.turn_id, tool_call_id=ctx.tool_call_id
        )
        self.pool.add(ctx.turn_id, result.evidences)
        return ToolOutput(content=result.to_markdown(), metadata={"hits": len(result.chunks)})

    def register(self, registry: ToolRegistry) -> None:
        registry.register(
            ToolDefinition(
                "call_agent",
                "Delegate a question to an authorised departmental Domain Agent (A2A).",
                schema(
                    {"agent_name": {"type": "string"}, "query": {"type": "string"}},
                    ["agent_name", "query"],
                ),
            ),
            self.call_agent,
            plugin_id="demo-a2a-router",
            timeout_seconds=120,
        )
        registry.register(
            ToolDefinition(
                "search_tkms",
                "Search the internal TKMS knowledge base (policies, runbooks).",
                schema({"query": {"type": "string"}}, ["query"]),
            ),
            self.search_tkms,
            plugin_id="demo-tkms",
            requires_tool_grant=True,
            parallel_safe=True,
        )


def agent_result_rule(request: LLMRequest) -> MockTurn | None:
    """Mock LLM rule: relay Domain Agent output verbatim (keeps the ag-grid block)."""
    last = request.messages[-1] if request.messages else None
    if last is None or last.role is not MessageRole.TOOL or last.name != "call_agent":
        return None
    if last.content.startswith("Error"):
        return MockTurn(
            text=f"I could not consult the domain agent: {last.content}",
            reasoning="The A2A call was refused; explaining the AAA restriction.",
        )
    return MockTurn(
        text=f"Here is what the domain agent reported:\n\n{last.content}",
        reasoning="The domain agent answered; presenting its data with a grid preview.",
    )


_HITL_WORDS = ("confirm", "ask me", "確認")
HITL_ANSWER_PREFIX = "[Answer to your question]"


def hitl_rule(request: LLMRequest) -> MockTurn | None:
    """Mock LLM rule: demo the ``ask_user`` human-in-the-loop round trip."""
    last = request.messages[-1] if request.messages else None
    if last is None or last.role is not MessageRole.USER:
        return None
    if last.content.startswith(HITL_ANSWER_PREFIX):
        choice = last.content[len(HITL_ANSWER_PREFIX) :].strip()
        return MockTurn(
            text=f"Thanks — proceeding with **{choice}**. The report will follow that format.",
            reasoning="The user answered the clarifying question; continuing.",
        )
    names = {t.get("name") or (t.get("function") or {}).get("name") for t in request.tools}
    if "ask_user" not in names or not any(w in last.content.lower() for w in _HITL_WORDS):
        return None
    call = ToolCallRecord(
        f"call_{new_id()}",
        "ask_user",
        {
            "question": "Which format should the report use?",
            "options": ["Executive summary", "Detailed table", "Chart deck"],
            "allow_free_text": True,
        },
    )
    return MockTurn(reasoning="I need the user to choose a format first.", tool_calls=(call,))


class UnavailableSandbox:
    """Fallback ``SandboxPort`` when the sandbox-executor package is not installed."""

    async def execute(self, auth: AuthContext, request: SandboxRequest) -> SandboxResult:
        return SandboxResult(exit_code=1, stderr="sandbox executor is not available here")


def default_sandbox(runtime: BffRuntime) -> SandboxPort:
    try:
        from agent_harness.adapters.outbound.sandbox_http import LocalSandboxAdapter

        return LocalSandboxAdapter(runtime.artifacts)
    except Exception:  # pragma: no cover - depends on optional package
        logger.warning("sandbox-executor unavailable; exec/grep fall back to an error stub")
        return UnavailableSandbox()


def turn_planner_hook() -> PreRunHook | None:
    """The Main Agent's ``client_options`` -> ``TurnPlan`` planner, so data-source / mode /
    approval options behave identically in in-process mode. The planner (and its business
    vocabulary) lives in the Main Agent package; a BFF-only install degrades to no plan."""
    try:
        from main_agent_service.plugins.turn_planner import DataSourceAndModePlannerHook
    except ImportError:  # pragma: no cover - depends on the installed packages
        logger.warning("main-agent-service not installed; client_options are ignored in-process")
        return None
    return DataSourceAndModePlannerHook()


def build_demo_orchestrator(
    runtime: BffRuntime,
    settings: BffSettings | None = None,
    *,
    llm: LLMEnginePort | None = None,
    sandbox: SandboxPort | None = None,
    config: OrchestratorConfig | None = None,
) -> TurnOrchestrator:
    settings = settings or BffSettings()
    if llm is None:
        llm = MockLLMAdapter(
            rules=(agent_result_rule, hitl_rule),
            delay_seconds=settings.mock_llm_delay_seconds,
            chunk_chars=12,
            artifact_store=runtime.artifacts,  # hydrate image refs like the real adapter
        )
    sandbox = sandbox or default_sandbox(runtime)
    skills = LayeredSkillRegistryAdapter(InMemorySkillSource(DEMO_SKILLS))
    pool = EvidencePool()

    hooks = HookBus()
    hooks.register_many(
        [
            InputGuardrailHook(),
            SourceReferenceHook(pool, MockSourceReferenceAdapter()),
            EvidenceCleanupHook(pool),
        ]
    )
    planner = turn_planner_hook()
    if planner is not None:
        hooks.register(planner)
    registry = ToolRegistry()
    registry.register_builtin(
        builtin_tools(
            artifacts=runtime.artifacts,
            sandbox=sandbox,
            sessions=runtime.sessions,
            skills=skills,
            bus=runtime.bus,
        )
    )
    DemoAgentTools(
        runtime,
        MockDomainA2AClientAdapter(
            runtime.artifacts, thinking_delay_seconds=settings.domain_thinking_delay_seconds
        ),
        MockTKMSAdapter(),
        pool,
    ).register(registry)
    vision = MultimodalVisionPlugin(runtime.artifacts, PillowMediaProcessor())
    for defn in vision.manifest.tools:
        registry.register(
            defn,
            vision.handlers[defn.name],
            plugin_id=vision.plugin_id,
            parallel_safe=defn.name in vision.parallel_safe,
        )

    return TurnOrchestrator(
        sessions=runtime.sessions,
        queue=runtime.queue,
        assembler=ContextAssembler(
            runtime.sessions, base_system_prompt=SYSTEM_PROMPT, context_window=llm.context_window
        ),
        dispatcher=ToolDispatcher(registry, hooks, runtime.artifacts),
        llm=llm,
        bus=runtime.bus,
        hooks=hooks,
        artifacts=runtime.artifacts,
        ingestion=runtime.ingestion,
        skills_provider=skills.list_effective_skills,
        config=config or OrchestratorConfig(attachment_wait_seconds=60.0),
    )
