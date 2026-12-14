"""Governance ports: AAA permissions, guardrails, telemetry."""

from __future__ import annotations

from collections.abc import Mapping
from contextlib import AbstractAsyncContextManager
from typing import Any, Protocol, runtime_checkable

from agent_harness.domain.auth import AuthContext, CapabilitySet
from agent_harness.domain.execution import GuardrailVerdict


@runtime_checkable
class PermissionPort(Protocol):
    async def resolve_capabilities(self, auth: AuthContext) -> CapabilitySet: ...

    async def is_allowed(self, auth: AuthContext, resource_type: str, resource_id: str) -> bool: ...


@runtime_checkable
class GuardrailPort(Protocol):
    async def check_input(self, auth: AuthContext, text: str) -> GuardrailVerdict: ...

    async def check_output(self, auth: AuthContext, text: str) -> GuardrailVerdict: ...


@runtime_checkable
class TelemetryPort(Protocol):
    def span(
        self,
        name: str,
        *,
        auth: AuthContext | None = None,
        attributes: Mapping[str, Any] | None = None,
    ) -> AbstractAsyncContextManager[None]: ...

    def record_event(self, name: str, attributes: Mapping[str, Any] | None = None) -> None: ...

    async def flush(self) -> None: ...
