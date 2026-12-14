"""Streaming events and cross-pod control signals (spec §5.3, §5.4)."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Any


class StreamEventType(StrEnum):
    THINKING = "thinking"
    DOMAIN_THINKING = "domain_thinking"  # bypasses Main Agent LLM context → SSE only
    TOOL_STATUS = "tool_status"
    TEXT_DELTA = "text_delta"
    CITATION = "citation"
    HITL_PROMPT = "hitl_prompt"
    DONE = "done"
    ERROR = "error"


@dataclass(frozen=True, slots=True)
class StreamEvent:
    event_type: StreamEventType
    session_id: str
    turn_id: str
    payload: Mapping[str, Any] = field(default_factory=dict)
    event_id: str | None = None  # assigned by RealtimeBusPort (monotonic per session)
    request_id: str | None = None  # A2A request id for domain_thinking
    created_at: datetime | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.event_type, StreamEventType):
            object.__setattr__(self, "event_type", StreamEventType(self.event_type))

    @property
    def enters_llm_context(self) -> bool:
        """Domain Agent thinking must never be fed back into the Main Agent LLM."""
        return self.event_type is not StreamEventType.DOMAIN_THINKING

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_type": self.event_type.value,
            "session_id": self.session_id,
            "turn_id": self.turn_id,
            "payload": dict(self.payload),
            "event_id": self.event_id,
            "request_id": self.request_id,
        }


class ControlSignalType(StrEnum):
    CANCEL = "cancel"
    FORCE_STEER = "force_steer"
    HITL_RESPONSE = "hitl_response"


@dataclass(frozen=True, slots=True)
class ControlSignal:
    signal_type: ControlSignalType
    session_id: str
    turn_id: str | None = None
    pending_input_id: str | None = None
    payload: Mapping[str, Any] = field(default_factory=dict)
