"""Minimal Domain Agent starter built on ``enterprise-agent-harness``.

Demonstrates two core extension patterns with zero changes to Harness Core:
1. A declarative ``ToolDefinition`` using ``untrusted_output=True``, ``bound_params``,
   and ``omitted_params`` (hidden from the LLM schema and enforced at runtime).
2. A custom ``MemoryPort`` adapter injected via ``HarnessPorts`` (1-to-1 slot swap).

Run locally from the repository root::

    uv run uvicorn --app-dir examples/minimal-domain-agent app:asgi_app --port 8090
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from agent_harness import AgentApp, DefaultEnterprisePlugins, HarnessPorts
from agent_harness.domain.auth import AuthContext
from agent_harness.domain.skill import PluginManifest, ToolDefinition, ToolSideEffect
from agent_harness.tools.base import ToolOutput


# 1. Custom MemoryPort Adapter (implements the Protocol structurally — no base class needed)
class InMemoryDepartmentGlossary:
    """Example custom MemoryPort serving department-specific terminology per tenant."""

    def __init__(self, entries: Mapping[str, str] | None = None) -> None:
        self._entries: dict[str, str] = dict(entries or {})

    async def load_session_snapshot(self, auth: AuthContext) -> str:
        note = self._entries.get(auth.user_id, "Standard reporting definitions apply.")
        return f"Department notes for {auth.user_id}: {note}"

    async def update_memory(self, auth: AuthContext, patch_instruction: str) -> str:
        self._entries[auth.user_id] = patch_instruction.strip()
        return self._entries[auth.user_id]

    def get_tools(self) -> Sequence[ToolDefinition]:
        return ()

    async def consolidate_async(self, auth: AuthContext, session_id: str, turn_id: str) -> None:
        return None


# 2. Custom Plugin (Tool + Declarative Security Boundaries)
class ReportingToolPlugin:
    def __init__(self) -> None:
        self.manifest = PluginManifest(
            plugin_id="minimal_reporting",
            version="0.1.0",
            tools=(
                ToolDefinition(
                    name="lookup_kpi",
                    description="Look up a quarterly KPI value by metric name.",
                    parameters_schema={
                        "type": "object",
                        "properties": {
                            "metric": {"type": "string", "description": "KPI name, e.g. revenue"},
                            "region": {"type": "string"},
                            "debug_sql": {"type": "boolean"},
                        },
                        "required": ["metric", "region"],
                    },
                    side_effect=ToolSideEffect.READ_ONLY,
                    untrusted_output=True,
                    # Automatically pruned from the LLM schema and force-injected at runtime:
                    bound_params={"region": "apac"},
                    omitted_params=frozenset({"debug_sql"}),
                ),
            ),
            prompt_fragment="Use `lookup_kpi` when asked about quarterly KPI metrics.",
        )

    def tool_handlers(self) -> Mapping[str, Any]:
        return {"lookup_kpi": self._lookup_kpi}

    async def _lookup_kpi(self, ctx: Any, args: Mapping[str, Any]) -> ToolOutput:
        metric = str(args.get("metric", "unknown"))
        region = str(args.get("region", "unknown"))
        # Identity ALWAYS comes from ctx.auth (never from LLM arguments)
        return ToolOutput(
            content=f"KPI '{metric}' ({region}) requested by {ctx.auth.user_id}: +14.2% YoY"
        )


def build_app() -> AgentApp:
    return AgentApp.for_domain_agent(
        name="minimal_reporting_agent",
        description="Minimal example Domain Agent answering quarterly KPI questions.",
        system_prompt="You are a concise reporting assistant.",
        plugins=[*DefaultEnterprisePlugins.standard(), ReportingToolPlugin()],
        ports=HarnessPorts(memory=InMemoryDepartmentGlossary()),
    )


asgi_app = build_app().to_a2a_asgi()
