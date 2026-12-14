"""Execution ports: Landlock sandbox, Google A2A client, document ingestion."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Protocol, runtime_checkable

from agent_harness.domain.auth import AuthContext
from agent_harness.domain.events import StreamEvent
from agent_harness.domain.execution import (
    A2ARequest,
    A2AResult,
    IngestionJob,
    SandboxRequest,
    SandboxResult,
)

ThinkingSink = Callable[[StreamEvent], Awaitable[None]]


@runtime_checkable
class SandboxPort(Protocol):
    async def execute(self, auth: AuthContext, request: SandboxRequest) -> SandboxResult: ...


@runtime_checkable
class A2AClientPort(Protocol):
    async def call_agent(
        self, auth: AuthContext, request: A2ARequest, *, thinking_sink: ThinkingSink
    ) -> A2AResult:
        """Domain thinking chunks go to ``thinking_sink`` (the session's SSE buffer)
        and MUST NOT be included in the returned result fed to the Main Agent LLM."""
        ...


@runtime_checkable
class DocumentIngestionPort(Protocol):
    async def submit(self, auth: AuthContext, job: IngestionJob) -> str: ...

    async def wait_ready(
        self, auth: AuthContext, artifact_id: str, *, timeout_seconds: float
    ) -> bool: ...
