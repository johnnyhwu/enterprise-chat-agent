"""Demo Domain Agents (finance / HR / ops) built with the SDK exactly like a department would.

Each agent is ``AgentApp.for_domain_agent(...).to_a2a_asgi()`` with a mock read-only SQL
MCP plugin (deterministic data shared with ``MockDomainA2AClientAdapter``) and a scripted
domain "brain" in mock mode. Run one per container for the ``A2A_MODE=http`` demo::

    DOMAIN_AGENT_NAME=finance_agent uvicorn main_agent_service.demo_domain_agents:create_demo_domain_app --factory
"""

from __future__ import annotations

import csv
import hashlib
import io
import os
from collections.abc import Mapping, Sequence
from typing import Any

from agent_harness import A2AServerPlugin, AgentApp, DefaultEnterprisePlugins, HarnessPorts
from agent_harness.adapters.inbound.a2a_server import AgentSkillCard
from agent_harness.adapters.mocks.mock_domain_a2a import DEFAULT_MOCK_AGENTS, MockAgentSpec
from agent_harness.adapters.outbound.pydantic_ai_llm import MockLLMAdapter, MockTurn
from agent_harness.domain.errors import ValidationError
from agent_harness.domain.llm import LLMRequest, MessageRole
from agent_harness.domain.session import ToolCallRecord
from agent_harness.domain.skill import PluginManifest, ToolDefinition
from agent_harness.ports.governance import PermissionPort
from agent_harness.tools.base import ToolContext, ToolOutput, req_str, schema

__all__ = [
    "DomainSqlMcpPlugin",
    "build_demo_domain_agent",
    "create_demo_domain_app",
    "domain_brain",
]

SUMMARY_PREFIX = "Summary: "


def _seed(agent: str, query: str) -> int:
    return int(hashlib.sha256(f"{agent}:{query}".encode()).hexdigest()[:8], 16)


class DomainSqlMcpPlugin:
    """Mock read-only departmental SQL MCP exposed as one tool: ``query_<dept>_sql``."""

    def __init__(self, spec: MockAgentSpec) -> None:
        self.spec = spec
        self.dept = spec.name.removesuffix("_agent")
        self.tool_name = f"query_{self.dept}_sql"
        self.manifest = PluginManifest(
            plugin_id=f"{self.dept}-sql-mcp",
            version="1.0.0",
            tools=(
                ToolDefinition(
                    self.tool_name,
                    f"Read-only {self.dept} data mart query: {spec.title.lower()}.",
                    schema({"question": {"type": "string"}}, ["question"]),
                ),
            ),
        )
        self.handlers = {self.tool_name: self.query}
        self.parallel_safe = (self.tool_name,)

    async def query(self, ctx: ToolContext, args: Mapping[str, Any]) -> ToolOutput:
        question = req_str(args, "question", max_len=4_000)
        rows = self.spec.rows(_seed(self.spec.name, question))
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(self.spec.columns)
        writer.writerows(rows)
        summary = self.spec.summarize(rows)
        return ToolOutput(
            content=f"{buf.getvalue().strip()}\n\n{SUMMARY_PREFIX}{summary}",
            metadata={
                "evidences": [
                    {
                        "source_type": "domain_agent",
                        "source_title": f"{self.spec.name}: {self.spec.title}",
                        "source_locator": f"sql://{self.dept}-datamart/{_seed(self.dept, question):08x}",
                        "excerpt": summary,
                    }
                ]
            },
        )


def domain_brain(plugin: DomainSqlMcpPlugin):
    """Mock domain LLM rule: think → query the SQL MCP → answer with the summary."""
    spec = plugin.spec

    def rule(request: LLMRequest) -> MockTurn | None:
        if not request.allow_tool_calls or not request.messages:
            return None
        last = request.messages[-1]
        if last.role is MessageRole.USER:
            digest = hashlib.sha256(last.content.encode()).hexdigest()[:12]
            return MockTurn(
                reasoning="\n".join(spec.thinking_steps[:2]) + "\n",
                tool_calls=(
                    ToolCallRecord(f"call_{digest}", plugin.tool_name, {"question": last.content}),
                ),
            )
        if last.role is MessageRole.TOOL and last.name == plugin.tool_name:
            summary = last.content.rsplit(SUMMARY_PREFIX, 1)[-1].strip()
            return MockTurn(
                reasoning=spec.thinking_steps[-1] + "\n", text=f"{spec.title}: {summary}"
            )
        return None

    return rule


def build_demo_domain_agent(
    name: str,
    *,
    permissions: PermissionPort | None = None,
    extra_plugins: Sequence[Any] = (),
    llm: Any = None,
) -> AgentApp:
    spec = DEFAULT_MOCK_AGENTS.get(name)
    if spec is None:
        raise ValidationError(f"unknown demo domain agent {name!r}")
    sql = DomainSqlMcpPlugin(spec)
    return AgentApp.for_domain_agent(
        name=name,
        description=f"{spec.title} (demo department agent, read-only SQL MCP).",
        plugins=[
            *DefaultEnterprisePlugins.standard(
                permissions=permissions,
                a2a=A2AServerPlugin(
                    skills=(
                        AgentSkillCard(
                            id=f"{sql.dept}-reporting",
                            name=spec.title,
                            description=f"Answer questions about {spec.title.lower()}.",
                            tags=(sql.dept, "reporting", "csv"),
                        ),
                    ),
                    version="1.0.0",
                ),
            ),
            sql,
            *extra_plugins,
        ],
        ports=HarnessPorts(llm=llm or MockLLMAdapter(rules=[domain_brain(sql)])),
    )


def create_demo_domain_app() -> Any:
    """``uvicorn --factory`` entrypoint; the agent is chosen by ``DOMAIN_AGENT_NAME``."""
    return build_demo_domain_agent(
        os.environ.get("DOMAIN_AGENT_NAME", "finance_agent")
    ).to_a2a_asgi()
