"""``GoogleA2AClientAdapter``: Main Agent -> Domain Agent calls (spec §2.1 #3, §8.1, §9 line 5).

Protocol: Google A2A JSON-RPC 2.0 ``message/stream`` over SSE (falls back to a plain JSON
``message/send`` result when the agent does not stream). Per call:

* the caller's ``sso_token`` is forwarded as ``Authorization: Bearer`` (the Domain Agent
  calls its own read-only SQL MCP with it); ``user_id`` is never sent;
* the one-time upload ticket (5-minute single-object PUT) is passed in message metadata;
* ``status-update`` messages while the task is ``working`` are *domain thinking*: they are
  sent to ``thinking_sink`` (normally :class:`BusThinkingSink`, which appends them to the
  session's ``RealtimeBusPort`` stream) and are NEVER part of the returned ``A2AResult``,
  so they never enter the Main Agent LLM context;
* final text comes from ``artifact-update`` text parts or the final status message;
* artifact ids are accepted only if they match the upload ticket issued for this call
  (a Domain Agent cannot point the Main Agent at someone else's artifact).
"""

from __future__ import annotations

import json
import logging
from collections.abc import AsyncIterator, Mapping
from typing import Any

from agent_harness.adapters.outbound._common import (
    AdapterUnavailableError,
    PermissionDeniedError,
    require_auth,
)
from agent_harness.domain.artifact import EvidenceItem, EvidenceSourceType
from agent_harness.domain.auth import AuthContext
from agent_harness.domain.common import new_id
from agent_harness.domain.errors import HarnessError
from agent_harness.domain.events import StreamEvent, StreamEventType
from agent_harness.domain.execution import A2ARequest, A2AResult
from agent_harness.ports.execution import ThinkingSink
from agent_harness.ports.realtime import RealtimeBusPort

__all__ = [
    "A2ACallError",
    "BusThinkingSink",
    "GoogleA2AClientAdapter",
    "domain_thinking_event",
]

logger = logging.getLogger(__name__)

MAX_RESULT_CHARS = 100_000
_TERMINAL_FAILED = {"failed", "canceled", "rejected"}


class A2ACallError(HarnessError):
    """The Domain Agent failed, rejected or cancelled the task."""


def domain_thinking_event(request: A2ARequest, text: str) -> StreamEvent:
    return StreamEvent(
        event_type=StreamEventType.DOMAIN_THINKING,
        session_id=request.session_id,
        turn_id=request.turn_id,
        payload={"agent": request.agent_name, "text": text},
        request_id=request.request_id,
    )


class BusThinkingSink:
    """``ThinkingSink`` that writes domain thinking straight to the session SSE buffer."""

    def __init__(self, bus: RealtimeBusPort, auth: AuthContext) -> None:
        self._bus = bus
        self._auth = auth

    async def __call__(self, event: StreamEvent) -> None:
        if event.event_type is not StreamEventType.DOMAIN_THINKING:
            raise ValueError("BusThinkingSink only accepts domain_thinking events")
        await self._bus.append_stream_event(self._auth, event)


def _parts_text(parts: Any) -> str:
    out: list[str] = []
    for part in parts or []:
        if isinstance(part, Mapping) and (part.get("kind") or part.get("type")) == "text":
            out.append(str(part.get("text", "")))
    return "".join(out)


def _parts_data(parts: Any) -> list[Mapping[str, Any]]:
    return [
        p["data"]
        for p in parts or []
        if isinstance(p, Mapping)
        and (p.get("kind") or p.get("type")) == "data"
        and isinstance(p.get("data"), Mapping)
    ]


class _Accumulator:
    def __init__(self, request: A2ARequest) -> None:
        self.request = request
        self.answer: list[str] = []
        self.final_message = ""
        self.artifact_ids: list[str] = []
        self.evidences: list[EvidenceItem] = []
        self.state = "working"

    def add_data(self, data: Mapping[str, Any]) -> None:
        allowed = self.request.upload_ticket.artifact_id if self.request.upload_ticket else None
        aid = data.get("artifact_id")
        if isinstance(aid, str):
            if aid == allowed and aid not in self.artifact_ids:
                self.artifact_ids.append(aid)
            elif aid != allowed:
                logger.warning("ignoring unsolicited artifact id from %s", self.request.agent_name)
        for ev in data.get("evidences") or []:
            if isinstance(ev, Mapping):
                self.evidences.append(
                    EvidenceItem(
                        source_type=EvidenceSourceType.DOMAIN_AGENT,
                        source_title=str(ev.get("title") or self.request.agent_name),
                        source_locator=str(ev.get("locator") or ""),
                        excerpt=str(ev.get("excerpt") or "")[:2_000],
                        turn_id=self.request.turn_id,
                    )
                )


class GoogleA2AClientAdapter:
    """``A2AClientPort`` over ``httpx.AsyncClient``."""

    def __init__(
        self,
        client: Any,
        *,
        agent_directory: Mapping[str, str] | None = None,
        timeout_seconds: float = 300.0,
    ) -> None:
        self._client = client
        self._directory = dict(agent_directory or {})
        self._timeout = timeout_seconds

    def _endpoint(self, auth: AuthContext, agent_name: str) -> str:
        info = next((a for a in auth.capabilities.domain_agents if a.name == agent_name), None)
        if info is None:
            raise PermissionDeniedError(f"domain agent {agent_name!r} is not granted")
        url = self._directory.get(agent_name) or info.agent_card_url
        if not url:
            raise AdapterUnavailableError(f"no endpoint configured for {agent_name!r}")
        return url

    def _rpc(self, request: A2ARequest) -> dict[str, Any]:
        # the agent's own scoped metadata first; transport keys always win over it
        metadata: dict[str, Any] = {
            **{str(k): v for k, v in (request.metadata or {}).items()},
            "session_id": request.session_id,
            "turn_id": request.turn_id,
        }
        metadata.pop("upload_ticket", None)
        if request.upload_ticket is not None:
            metadata["upload_ticket"] = {
                "url": request.upload_ticket.url,
                "method": request.upload_ticket.method.value,
                "object_key": request.upload_ticket.object_key,
                "artifact_id": request.upload_ticket.artifact_id,
                "expires_at": request.upload_ticket.expires_at.isoformat(),
            }
        return {
            "jsonrpc": "2.0",
            "id": request.request_id,
            "method": "message/stream",
            "params": {
                "message": {
                    "role": "user",
                    "kind": "message",
                    "messageId": new_id(),
                    "contextId": request.session_id,
                    "parts": [{"kind": "text", "text": request.query}],
                },
                "metadata": metadata,
            },
        }

    async def call_agent(
        self, auth: AuthContext, request: A2ARequest, *, thinking_sink: ThinkingSink
    ) -> A2AResult:
        require_auth(auth)
        import httpx

        url = self._endpoint(auth, request.agent_name)
        headers = {
            "Authorization": f"Bearer {auth.sso_token}",
            "Accept": "text/event-stream, application/json",
            "X-Request-ID": request.request_id,
        }
        acc = _Accumulator(request)
        try:
            async with self._client.stream(
                "POST", url, json=self._rpc(request), headers=headers, timeout=self._timeout
            ) as response:
                if response.status_code in (401, 403):
                    raise PermissionDeniedError(f"{request.agent_name} rejected the caller")
                if response.status_code >= 400:
                    raise AdapterUnavailableError(
                        f"{request.agent_name} returned HTTP {response.status_code}"
                    )
                ctype = response.headers.get("content-type", "")
                if "text/event-stream" in ctype:
                    async for message in _sse_messages(response.aiter_lines()):
                        await self._handle(message, acc, thinking_sink)
                else:
                    await self._handle(json.loads(await response.aread()), acc, thinking_sink)
        except httpx.HTTPError as exc:
            raise AdapterUnavailableError(f"A2A call to {request.agent_name} failed") from exc

        if acc.state in _TERMINAL_FAILED:
            raise A2ACallError(f"{request.agent_name} task {acc.state}: {acc.final_message}")
        content = "".join(acc.answer).strip() or acc.final_message.strip()
        return A2AResult(
            agent_name=request.agent_name,
            request_id=request.request_id,
            content=content[:MAX_RESULT_CHARS],
            evidences=tuple(acc.evidences),
            artifact_ids=tuple(acc.artifact_ids),
        )

    async def _handle(
        self, message: Mapping[str, Any], acc: _Accumulator, sink: ThinkingSink
    ) -> None:
        if "error" in message:
            err = message["error"] or {}
            raise A2ACallError(f"{acc.request.agent_name}: {err.get('message', 'error')}")
        result = message.get("result", message)
        if not isinstance(result, Mapping):
            return
        kind = result.get("kind")
        if kind == "status-update":
            status = result.get("status") or {}
            state = str(status.get("state", "working"))
            text = _parts_text((status.get("message") or {}).get("parts"))
            for data in _parts_data((status.get("message") or {}).get("parts")):
                acc.add_data(data)
            acc.state = state
            if result.get("final") or state in _TERMINAL_FAILED or state == "completed":
                acc.final_message = text or acc.final_message
            elif text:
                await sink(domain_thinking_event(acc.request, text))  # bypasses the LLM
        elif kind == "artifact-update":
            artifact = result.get("artifact") or {}
            acc.answer.append(_parts_text(artifact.get("parts")))
            for data in _parts_data(artifact.get("parts")):
                acc.add_data(data)
        elif kind == "task":
            status = result.get("status") or {}
            acc.state = str(status.get("state", acc.state))
            acc.final_message = _parts_text((status.get("message") or {}).get("parts"))
            for artifact in result.get("artifacts") or []:
                acc.answer.append(_parts_text(artifact.get("parts")))
                for data in _parts_data(artifact.get("parts")):
                    acc.add_data(data)
        elif kind == "message":
            acc.final_message = _parts_text(result.get("parts"))
            acc.state = "completed"


async def _sse_messages(lines: AsyncIterator[str]) -> AsyncIterator[Mapping[str, Any]]:
    """Minimal SSE parser: joins ``data:`` lines; a blank line dispatches the event."""
    data: list[str] = []
    async for line in lines:
        if line == "":
            if data:
                payload = "\n".join(data)
                data = []
                try:
                    parsed = json.loads(payload)
                except ValueError:
                    logger.warning("dropping malformed A2A SSE payload")
                    continue
                if isinstance(parsed, Mapping):
                    yield parsed
            continue
        if line.startswith(":"):
            continue
        if line.startswith("data:"):
            data.append(line[5:].lstrip(" "))
    if data:
        try:
            parsed = json.loads("\n".join(data))
        except ValueError:
            return
        if isinstance(parsed, Mapping):
            yield parsed
