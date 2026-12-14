"""LLM engine port (PydanticAI + LiteLLM/vLLM adapter lives in adapters/outbound)."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Protocol, runtime_checkable

from agent_harness.domain.auth import AuthContext
from agent_harness.domain.llm import LLMRequest, LLMResponse, LLMStreamDelta


@runtime_checkable
class LLMEnginePort(Protocol):
    async def complete(self, auth: AuthContext, request: LLMRequest) -> LLMResponse: ...

    def stream(self, auth: AuthContext, request: LLMRequest) -> AsyncIterator[LLMStreamDelta]: ...

    def count_tokens(self, request: LLMRequest) -> int: ...

    @property
    def context_window(self) -> int: ...
