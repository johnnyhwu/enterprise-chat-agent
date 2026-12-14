"""``MockTelemetryAdapter``: in-memory ``TelemetryPort`` for test assertions."""

from __future__ import annotations

import time
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any

from agent_harness.adapters.outbound.langfuse_otel import sanitize_attributes
from agent_harness.domain.auth import AuthContext

__all__ = ["MockTelemetryAdapter", "RecordedEvent", "RecordedSpan"]


@dataclass(slots=True)
class RecordedSpan:
    name: str
    span_id: int
    parent_id: int | None
    user_id: str | None
    attributes: dict[str, Any]
    started_at: float
    ended_at: float | None = None
    status: str = "ok"
    error: str | None = None
    events: list[RecordedEvent] = field(default_factory=list)

    @property
    def duration(self) -> float:
        return (self.ended_at or self.started_at) - self.started_at


@dataclass(frozen=True, slots=True)
class RecordedEvent:
    name: str
    attributes: dict[str, Any]
    span_id: int | None


class MockTelemetryAdapter:
    def __init__(self) -> None:
        self.spans: list[RecordedSpan] = []
        self.events: list[RecordedEvent] = []
        self.flush_count = 0
        self._current: ContextVar[RecordedSpan | None] = ContextVar(
            f"mock_span_{id(self)}", default=None
        )

    @asynccontextmanager
    async def span(
        self,
        name: str,
        *,
        auth: AuthContext | None = None,
        attributes: Mapping[str, Any] | None = None,
    ) -> AsyncIterator[None]:
        parent = self._current.get()
        record = RecordedSpan(
            name=name,
            span_id=len(self.spans) + 1,
            parent_id=parent.span_id if parent else None,
            user_id=auth.user_id if auth else None,
            attributes=sanitize_attributes(attributes),
            started_at=time.monotonic(),
        )
        self.spans.append(record)
        token = self._current.set(record)
        try:
            yield None
        except BaseException as exc:
            record.status = "error"
            record.error = f"{type(exc).__name__}: {exc}"
            raise
        finally:
            record.ended_at = time.monotonic()
            self._current.reset(token)

    def record_event(self, name: str, attributes: Mapping[str, Any] | None = None) -> None:
        current = self._current.get()
        event = RecordedEvent(
            name, sanitize_attributes(attributes), current.span_id if current else None
        )
        self.events.append(event)
        if current is not None:
            current.events.append(event)

    async def flush(self) -> None:
        self.flush_count += 1

    def find_spans(self, name: str) -> list[RecordedSpan]:
        return [s for s in self.spans if s.name == name]
