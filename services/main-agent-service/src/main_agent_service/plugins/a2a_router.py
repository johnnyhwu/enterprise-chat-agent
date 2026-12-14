"""``call_agent`` Main Plugin: route a question to a Domain Agent over Google A2A (spec §7.1).

Per call:

1. **AAA check** — the caller's ``CapabilitySet`` must grant the agent; the agent must
   also be configured in ``agent_config.yaml``. Unknown and forbidden agents produce the
   same message so the model (or a prompt-injected user) learns nothing about agents it
   cannot use.
2. **Upload ticket** — a one-time, 5-minute, single-object PUT ticket bound to this
   user/session/branch so the agent can return a CSV without any storage credentials.
3. **Thinking bypass** — the agent's thinking stream goes through a session-bound sink
   straight to ``RealtimeBusPort`` (UI SSE) as ``domain_thinking`` events. It is never
   part of the tool result, so it never enters the Main Agent LLM context (spec §9 line 5).
4. **Evidence** — returned evidence (or a synthesised one) is registered in the per-turn
   ``EvidencePool`` and persisted in the tool-result metadata for Source References.
5. **Scoped metadata** — ``ctx.a2a_metadata[agent_name]`` (from the turn's ``TurnPlan``)
   is forwarded as ``A2ARequest.metadata``; an agent never sees another agent's entry.
"""

from __future__ import annotations

import dataclasses
import logging
from collections.abc import Mapping
from typing import Any

from agent_harness.adapters.outbound._common import AdapterUnavailableError, PermissionDeniedError
from agent_harness.domain.artifact import EvidenceItem, EvidenceSourceType, PresignedTicket
from agent_harness.domain.common import new_id
from agent_harness.domain.errors import HarnessError, NotFoundError
from agent_harness.domain.events import StreamEvent, StreamEventType
from agent_harness.domain.execution import A2ARequest
from agent_harness.domain.skill import PluginManifest, ToolDefinition
from agent_harness.ports.execution import A2AClientPort
from agent_harness.ports.realtime import RealtimeBusPort
from agent_harness.ports.storage import ArtifactStorePort
from agent_harness.tools.base import (
    ToolContext,
    ToolOutput,
    a2a_metadata_for,
    error,
    req_str,
    schema,
)

from main_agent_service.config import AgentDirectory
from main_agent_service.plugins.evidence import (
    EVIDENCE_METADATA_KEY,
    EvidencePool,
    evidence_to_dict,
)

__all__ = ["CALL_AGENT_TOOL", "A2ARouterPlugin"]

logger = logging.getLogger(__name__)

MAX_QUERY_CHARS = 8_000
MAX_THINKING_EVENTS = 500
UPLOAD_TICKET_TTL_SECONDS = 300

CALL_AGENT_TOOL = ToolDefinition(
    name="call_agent",
    description=(
        "Delegate a question to one of the enterprise Domain Agents listed in the system "
        "prompt (finance, HR, operations data). Pass a self-contained question. Returns the "
        "agent's answer and the workspace path of any CSV it produced."
    ),
    parameters_schema=schema(
        {
            "agent_name": {"type": "string", "description": "Exact name of the domain agent."},
            "query": {"type": "string", "description": "Self-contained question for the agent."},
        },
        ["agent_name", "query"],
    ),
    # Domain Agent answers cross the trust boundary: fenced by the core dispatcher
    untrusted_output=True,
)


class A2ARouterPlugin:
    plugin_id = "a2a-router"

    def __init__(
        self,
        client: A2AClientPort,
        bus: RealtimeBusPort,
        directory: AgentDirectory,
        *,
        artifacts: ArtifactStorePort | None = None,
        evidence_pool: EvidencePool | None = None,
    ) -> None:
        self._client = client
        self._bus = bus
        self._directory = directory
        self._artifacts = artifacts
        self._pool = evidence_pool
        self.manifest = PluginManifest(
            plugin_id=self.plugin_id, version="1.0.0", tools=(CALL_AGENT_TOOL,)
        )
        self.handlers = {"call_agent": self.call_agent}

    async def call_agent(self, ctx: ToolContext, args: Mapping[str, Any]) -> ToolOutput:
        name = req_str(args, "agent_name", max_len=64).strip()
        query = req_str(args, "query", max_len=MAX_QUERY_CHARS).strip()
        unavailable = f"domain agent '{name}' is not available to you"
        if not ctx.auth.capabilities.allows_agent(name) or self._directory.get(name) is None:
            return error(unavailable, agent_name=name, denied=True)

        request_id = new_id()
        request = A2ARequest(
            agent_name=name,
            query=query,
            session_id=ctx.session_id,
            turn_id=ctx.turn_id,
            request_id=request_id,
            upload_ticket=await self._upload_ticket(ctx, name),
            metadata=a2a_metadata_for(ctx, name),
        )
        forwarded = 0

        async def thinking_sink(event: StreamEvent) -> None:
            nonlocal forwarded
            if (
                event.event_type is not StreamEventType.DOMAIN_THINKING
                or event.session_id != ctx.session_id
                or event.request_id != request_id
            ):
                logger.warning("dropping out-of-scope thinking event from %s", name)
                return
            if forwarded >= MAX_THINKING_EVENTS:
                return
            forwarded += 1
            await self._bus.append_stream_event(ctx.auth, event)  # UI only, never the LLM

        try:
            result = await self._client.call_agent(ctx.auth, request, thinking_sink=thinking_sink)
        except (PermissionDeniedError, NotFoundError):
            return error(unavailable, agent_name=name, denied=True)
        except AdapterUnavailableError:
            return error(f"domain agent '{name}' is unreachable right now; try again later")
        except HarnessError as exc:
            return error(f"domain agent '{name}' failed: {exc}")

        evidences = self._evidences(ctx, name, request_id, result.content, result.evidences)
        if self._pool is not None:
            self._pool.add(ctx.auth, ctx.session_id, ctx.turn_id, evidences)
        files = await self._files(ctx, result.artifact_ids)

        content = f"[{name}] {result.content.strip()}"
        if files:
            content += "\n\nFiles returned by the agent:\n" + "\n".join(f"- {p}" for p in files)
        return ToolOutput(
            content=content,
            metadata={
                "agent_name": name,
                "request_id": request_id,
                "artifact_ids": list(result.artifact_ids),
                "files": files,
                "domain_thinking_events": forwarded,
                EVIDENCE_METADATA_KEY: [evidence_to_dict(e) for e in evidences],
            },
        )

    # ------------------------------------------------------------------ helpers
    async def _upload_ticket(self, ctx: ToolContext, agent: str) -> PresignedTicket | None:
        if self._artifacts is None or not ctx.branch_id:
            return None
        try:
            return await self._artifacts.issue_scoped_upload_ticket(
                ctx.auth,
                ctx.session_id,
                ctx.branch_id,
                f"{agent}_result.csv",
                ttl_seconds=UPLOAD_TICKET_TTL_SECONDS,
            )
        except HarnessError:
            logger.warning("no upload ticket for %s; continuing without file return", agent)
            return None

    @staticmethod
    def _evidences(
        ctx: ToolContext,
        agent: str,
        request_id: str,
        content: str,
        provided: tuple[EvidenceItem, ...],
    ) -> list[EvidenceItem]:
        items = list(provided)
        if not items and content.strip():
            items = [
                EvidenceItem(
                    source_type=EvidenceSourceType.DOMAIN_AGENT,
                    source_title=agent,
                    source_locator=f"a2a://{agent}/{request_id}",
                    excerpt=content[:2_000],
                )
            ]
        return [
            dataclasses.replace(
                e,
                source_type=EvidenceSourceType.DOMAIN_AGENT,
                turn_id=ctx.turn_id,
                tool_call_id=ctx.tool_call_id,
            )
            for e in items[:20]
        ]

    async def _files(self, ctx: ToolContext, artifact_ids: tuple[str, ...]) -> list[str]:
        if self._artifacts is None:
            return []
        paths: list[str] = []
        for aid in artifact_ids:
            try:
                ref = await self._artifacts.get_ref(ctx.auth, aid)
            except HarnessError:
                continue  # e.g. ticket never used; never surface foreign artifacts
            if ref.user_id == ctx.auth.user_id and ref.session_id == ctx.session_id:
                paths.append(ref.virtual_path)
        return paths
