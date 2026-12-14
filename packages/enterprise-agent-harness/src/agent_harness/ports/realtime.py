"""Cross-pod control signals + SSE replay buffer (Redis primary / PG fallback)."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Protocol, runtime_checkable

from agent_harness.domain.auth import AuthContext
from agent_harness.domain.events import ControlSignal, StreamEvent


@runtime_checkable
class RealtimeBusPort(Protocol):
    """Implementations MUST verify ``session.user_id == auth.user_id`` before
    publishing, subscribing or replaying (spec §9, defence line 5)."""

    async def publish_control(self, auth: AuthContext, signal: ControlSignal) -> None: ...

    def subscribe_control(
        self, auth: AuthContext, session_id: str
    ) -> AsyncIterator[ControlSignal]: ...

    async def append_stream_event(self, auth: AuthContext, event: StreamEvent) -> str:
        """Persist the event and return its monotonically increasing ``event_id``."""
        ...

    def replay_and_stream(
        self, auth: AuthContext, session_id: str, last_event_id: str | None
    ) -> AsyncIterator[StreamEvent]: ...
