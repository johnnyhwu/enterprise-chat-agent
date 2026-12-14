"""``MockDomainA2AClientAdapter``: simulated finance / HR / ops Domain Agents (spec §12.1).

Per call it mimics a real A2A Domain Agent:

1. checks the caller's AAA grant for the agent (``PermissionDeniedError`` otherwise);
2. streams a few ``domain_thinking`` events to ``thinking_sink`` (the session SSE buffer;
   use ``BusThinkingSink``) — these are never included in the returned result;
3. when an upload ticket is supplied, "uploads" a deterministic CSV report through the
   ``ArtifactStorePort`` on the ticket's session/branch (tenant-checked);
4. returns a concise final answer + ``domain_agent`` evidence + the CSV artifact id.

The scoped ``A2ARequest.metadata`` (``TurnPlan.a2a_metadata[agent]``) is recorded per
call in ``received_metadata`` and, when it names ``spaces``, echoed in the answer — the
same information a real agent receives in the JSON-RPC ``params.metadata``.

Data is a pure function of ``(agent, query)`` so load tests are reproducible.
"""

from __future__ import annotations

import asyncio
import csv
import hashlib
import io
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass

from agent_harness.adapters.outbound._common import PermissionDeniedError, require_auth
from agent_harness.adapters.outbound.a2a_client import domain_thinking_event
from agent_harness.domain.artifact import EvidenceItem, EvidenceSourceType, TicketMethod
from agent_harness.domain.auth import AuthContext
from agent_harness.domain.errors import ArtifactNotFoundError, NotFoundError, ValidationError
from agent_harness.domain.execution import A2ARequest, A2AResult
from agent_harness.ports.execution import ThinkingSink
from agent_harness.ports.storage import ArtifactStorePort

__all__ = ["DEFAULT_MOCK_AGENTS", "MockAgentSpec", "MockDomainA2AClientAdapter"]

_KEY_RE = re.compile(
    r"^users/(?P<user>[^/]+)/sessions/(?P<session>[^/]+)/branches/(?P<branch>[^/]+)"
    r"/artifacts/(?P<artifact>[^/]+)/(?P<name>[^/]+)$"
)


@dataclass(frozen=True, slots=True)
class MockAgentSpec:
    name: str
    title: str
    thinking_steps: tuple[str, ...]
    columns: tuple[str, ...]
    rows: Callable[[int], list[tuple[object, ...]]]
    summarize: Callable[[list[tuple[object, ...]]], str]


def _seed(agent: str, query: str) -> int:
    return int(hashlib.sha256(f"{agent}:{query}".encode()).hexdigest()[:8], 16)


def _finance_rows(seed: int) -> list[tuple[object, ...]]:
    regions = ("North", "Central", "South", "Overseas")
    return [
        (f"Q{q}", region, 100 + (seed >> (q + i)) % 400)
        for q in range(1, 5)
        for i, region in enumerate(regions)
    ]


def _hr_rows(seed: int) -> list[tuple[object, ...]]:
    depts = ("Engineering", "Sales", "Finance", "HR", "Operations")
    return [
        (d, 20 + (seed >> i) % 180, round(((seed >> (i + 3)) % 90) / 10, 1))
        for i, d in enumerate(depts)
    ]


def _ops_rows(seed: int) -> list[tuple[object, ...]]:
    services = ("api-gateway", "billing", "search", "auth")
    return [
        (s, (seed >> i) % 12, round(99 + ((seed >> (i + 5)) % 100) / 100, 2))
        for i, s in enumerate(services)
    ]


def _finance_summary(rows: list[tuple[object, ...]]) -> str:
    totals: dict[str, int] = {}
    for quarter, _region, revenue in rows:
        totals[str(quarter)] = totals.get(str(quarter), 0) + int(revenue)  # type: ignore[call-overload]
    best = max(totals, key=totals.__getitem__)
    return f"Total revenue is {sum(totals.values())}M TWD; the strongest quarter was {best} ({totals[best]}M TWD)."


def _hr_summary(rows: list[tuple[object, ...]]) -> str:
    total = sum(int(r[1]) for r in rows)  # type: ignore[call-overload]
    top = max(rows, key=lambda r: float(r[2]))  # type: ignore[arg-type]
    return f"Headcount is {total} across {len(rows)} departments; highest attrition is {top[0]} ({top[2]}%)."


def _ops_summary(rows: list[tuple[object, ...]]) -> str:
    incidents = sum(int(r[1]) for r in rows)  # type: ignore[call-overload]
    worst = min(rows, key=lambda r: float(r[2]))  # type: ignore[arg-type]
    return f"{incidents} incidents this quarter; lowest uptime is {worst[0]} at {worst[2]}%."


DEFAULT_MOCK_AGENTS: dict[str, MockAgentSpec] = {
    "finance_agent": MockAgentSpec(
        "finance_agent",
        "Quarterly revenue by region",
        (
            "Parsing the finance question and resolving the reporting period.",
            "Querying the read-only finance SQL MCP for revenue by quarter and region.",
            "Aggregating totals and preparing the CSV export.",
        ),
        ("quarter", "region", "revenue_m_twd"),
        _finance_rows,
        _finance_summary,
    ),
    "hr_agent": MockAgentSpec(
        "hr_agent",
        "Headcount and attrition by department",
        (
            "Identifying the HR metrics requested.",
            "Querying the HR data mart for headcount and attrition.",
            "Preparing the department breakdown.",
        ),
        ("department", "headcount", "attrition_pct"),
        _hr_rows,
        _hr_summary,
    ),
    "ops_agent": MockAgentSpec(
        "ops_agent",
        "Incidents and uptime by service",
        (
            "Collecting incident tickets for the period.",
            "Computing uptime from monitoring data.",
            "Ranking services by reliability.",
        ),
        ("service", "incidents", "uptime_pct"),
        _ops_rows,
        _ops_summary,
    ),
}


class MockDomainA2AClientAdapter:
    """``A2AClientPort`` mock backed by deterministic agent specs."""

    def __init__(
        self,
        artifact_store: ArtifactStorePort,
        *,
        agents: Mapping[str, MockAgentSpec] | None = None,
        thinking_delay_seconds: float = 0.0,
    ) -> None:
        self._store = artifact_store
        self._agents = dict(agents or DEFAULT_MOCK_AGENTS)
        self._delay = thinking_delay_seconds
        self.calls: list[str] = []
        self.received_metadata: dict[str, dict[str, object]] = {}

    async def call_agent(
        self, auth: AuthContext, request: A2ARequest, *, thinking_sink: ThinkingSink
    ) -> A2AResult:
        require_auth(auth)
        if not auth.capabilities.allows_agent(request.agent_name):
            raise PermissionDeniedError(f"domain agent {request.agent_name!r} is not granted")
        spec = self._agents.get(request.agent_name)
        if spec is None:
            raise NotFoundError(f"unknown domain agent {request.agent_name!r}")
        self.calls.append(request.request_id)
        metadata = dict(request.metadata or {})
        self.received_metadata[request.request_id] = metadata

        for step in spec.thinking_steps:
            if self._delay:
                await asyncio.sleep(self._delay)
            await thinking_sink(domain_thinking_event(request, f"[{spec.name}] {step}"))

        rows = spec.rows(_seed(spec.name, request.query))
        artifact_ids: tuple[str, ...] = ()
        csv_note = ""
        if request.upload_ticket is not None:
            ref = await self._upload_csv(auth, request, spec, rows)
            artifact_ids = (ref.artifact_id,)
            csv_note = f" Full data: {ref.virtual_path}"

        spaces = metadata.get("spaces")
        scope_note = ""
        if isinstance(spaces, list | tuple) and spaces:
            scope_note = f" (scoped to: {', '.join(str(s) for s in spaces)})"
        content = f"{spec.title}{scope_note}: {spec.summarize(rows)}{csv_note}"
        evidence = EvidenceItem(
            source_type=EvidenceSourceType.DOMAIN_AGENT,
            source_title=f"{spec.name}: {spec.title}",
            source_locator=f"a2a://{spec.name}/{request.request_id}",
            excerpt=content[:500],
            turn_id=request.turn_id,
        )
        return A2AResult(
            agent_name=spec.name,
            request_id=request.request_id,
            content=content,
            evidences=(evidence,),
            artifact_ids=artifact_ids,
        )

    async def _upload_csv(
        self,
        auth: AuthContext,
        request: A2ARequest,
        spec: MockAgentSpec,
        rows: Sequence[tuple[object, ...]],
    ):
        ticket = request.upload_ticket
        assert ticket is not None
        if ticket.method is not TicketMethod.PUT:
            raise ValidationError("upload ticket must allow PUT")
        match = _KEY_RE.match(ticket.object_key)
        if match is None or match["user"] != auth.user_id or match["session"] != request.session_id:
            raise ArtifactNotFoundError(ticket.artifact_id or ticket.object_key)
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(spec.columns)
        writer.writerows(rows)
        return await self._store.put_bytes(
            auth,
            request.session_id,
            match["branch"],
            f"/agents/{spec.name}/{re.sub(r'[^A-Za-z0-9_-]', '_', request.request_id)[:64]}.csv",
            buf.getvalue().encode("utf-8"),
            "text/csv",
        )
