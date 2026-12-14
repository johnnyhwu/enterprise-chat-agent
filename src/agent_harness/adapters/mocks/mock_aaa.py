"""``MockAAAPermissionAdapter``: deterministic enterprise personas for Phase 1 (spec §12.1).

Personas (keyed by verified ``auth.user_id``):

* ``alice`` — platform power user: every Domain Agent, every skill, all MCP tools.
* ``bob``   — finance analyst: ``finance_agent`` only, finance skills, TKMS search.
* ``carol`` — new joiner: no Domain Agents, only the basic skills, TKMS search.
* anyone else — the ``default`` persona (same as ``carol``), so load-test users work.

Grants are cached for 60s per ``sha256(sso_token)`` + user, like the real adapter.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace

from agent_harness.adapters.outbound._common import require_auth, token_cache_key
from agent_harness.adapters.outbound.aaa_client import capability_allows
from agent_harness.domain.auth import AuthContext, CapabilitySet, DomainAgentInfo

__all__ = [
    "CHART_SKILLS",
    "DEFAULT_PERSONAS",
    "MOCK_DOMAIN_AGENTS",
    "MockAAAPermissionAdapter",
    "Persona",
    "demo_personas",
]

MOCK_DOMAIN_AGENTS: dict[str, DomainAgentInfo] = {
    "finance_agent": DomainAgentInfo(
        name="finance_agent",
        description="Quarterly revenue, budget execution and expense breakdowns (CSV output).",
        agent_card_url="http://finance-agent.internal/a2a",
        aaa_resource_id="agent:finance",
    ),
    "hr_agent": DomainAgentInfo(
        name="hr_agent",
        description="Headcount, attrition and leave statistics by department (CSV output).",
        agent_card_url="http://hr-agent.internal/a2a",
        aaa_resource_id="agent:hr",
    ),
    "ops_agent": DomainAgentInfo(
        name="ops_agent",
        description="Incident counts, MTTR and service uptime reports (CSV output).",
        agent_card_url="http://ops-agent.internal/a2a",
        aaa_resource_id="agent:ops",
    ),
}

BASIC_SKILLS = frozenset({"data-analysis", "chart-builder", "report-writing"})


@dataclass(frozen=True, slots=True)
class Persona:
    agents: tuple[str, ...]
    skills: frozenset[str]
    mcp_tools: frozenset[str]
    scopes: frozenset[str]

    def to_capabilities(self) -> CapabilitySet:
        return CapabilitySet(
            domain_agents=tuple(MOCK_DOMAIN_AGENTS[a] for a in self.agents),
            skills=self.skills,
            mcp_tools=self.mcp_tools,
            scopes=self.scopes,
        )


DEFAULT_PERSONAS: dict[str, Persona] = {
    "alice": Persona(
        agents=("finance_agent", "hr_agent", "ops_agent"),
        skills=BASIC_SKILLS | {"finance-reporting", "hr-analytics", "ops-runbooks"},
        mcp_tools=frozenset({"search_tkms", "source_reference"}),
        scopes=frozenset({"employee", "finance", "hr", "ops", "plugins:all"}),
    ),
    "bob": Persona(
        agents=("finance_agent",),
        skills=BASIC_SKILLS | {"finance-reporting"},
        mcp_tools=frozenset({"search_tkms", "source_reference"}),
        scopes=frozenset({"employee", "finance"}),
    ),
    "carol": Persona(
        agents=(),
        skills=frozenset({"data-analysis", "report-writing"}),
        mcp_tools=frozenset({"search_tkms"}),
        scopes=frozenset({"employee"}),
    ),
}
DEFAULT_PERSONAS["default"] = DEFAULT_PERSONAS["carol"]

CHART_SKILLS = frozenset({"ag-chart", "ag-grid"})


def demo_personas() -> dict[str, Persona]:
    """Demo personas plus charting skills: alice/bob get both, carol only ag-grid.

    Shared by every demo deployment (Main Agent service and the BFF's in-process mode)
    so ``/api/v1/me`` and skill loading agree regardless of dispatch mode.
    """
    personas = {
        k: replace(v, skills=v.skills | CHART_SKILLS)
        for k, v in DEFAULT_PERSONAS.items()
        if k in ("alice", "bob")
    }
    carol = DEFAULT_PERSONAS["carol"]
    personas["carol"] = replace(carol, skills=carol.skills | {"ag-grid"})
    personas["default"] = personas["carol"]
    return personas


class MockAAAPermissionAdapter:
    """``PermissionPort`` mock with persona grants, simulated latency and a 60s cache."""

    def __init__(
        self,
        personas: Mapping[str, Persona] | None = None,
        *,
        ttl_seconds: float = 60.0,
        latency_seconds: float = 0.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._personas = dict(personas or DEFAULT_PERSONAS)
        self._ttl = ttl_seconds
        self._latency = latency_seconds
        self._clock = clock
        self._cache: dict[str, tuple[float, CapabilitySet]] = {}
        self.lookup_count = 0

    def _persona(self, user_id: str) -> Persona:
        persona = self._personas.get(user_id) or self._personas.get(user_id.split("@", 1)[0])
        return (
            persona
            or self._personas.get("default")
            or Persona((), frozenset(), frozenset(), frozenset())
        )

    async def resolve_capabilities(self, auth: AuthContext) -> CapabilitySet:
        require_auth(auth)
        key = f"{token_cache_key(auth.sso_token)}:{auth.user_id}"
        cached = self._cache.get(key)
        now = self._clock()
        if cached is not None and cached[0] > now:
            return cached[1]
        self.lookup_count += 1
        if self._latency:
            await asyncio.sleep(self._latency)
        caps = self._persona(auth.user_id).to_capabilities()
        self._cache[key] = (now + self._ttl, caps)
        return caps

    async def is_allowed(self, auth: AuthContext, resource_type: str, resource_id: str) -> bool:
        caps = await self.resolve_capabilities(auth)
        return capability_allows(caps, resource_type, resource_id)
