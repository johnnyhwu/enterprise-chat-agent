"""Antigravity-style pending input queue (spec §5.3)."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum

from agent_harness.domain.common import new_id
from agent_harness.domain.errors import InvalidStateTransitionError, ValidationError

MAX_PENDING_CONTENT_CHARS = 100_000


class InjectionMode(StrEnum):
    NEXT_ITER = "next_iter"  # default: inject at the next iteration boundary
    FORCE_STEER = "force_steer"  # cancel in-flight work and inject immediately
    AFTER_TURN = "after_turn"  # start a new turn once the current one finishes


class PendingStatus(StrEnum):
    QUEUED = "queued"
    CONSUMED = "consumed"
    CANCELLED = "cancelled"

    def can_transition_to(self, target: PendingStatus) -> bool:
        return self is PendingStatus.QUEUED and target in (
            PendingStatus.CONSUMED,
            PendingStatus.CANCELLED,
        )


def ensure_transition(current: PendingStatus, target: PendingStatus) -> None:
    if not current.can_transition_to(target):
        raise InvalidStateTransitionError(f"pending input cannot go {current} -> {target}")


def ensure_editable(current: PendingStatus) -> None:
    if current is not PendingStatus.QUEUED:
        raise InvalidStateTransitionError(
            f"pending input is {current}; only queued items are editable"
        )


def validate_content(content: str) -> str:
    if not isinstance(content, str) or not content.strip():
        raise ValidationError("pending input content must be non-empty")
    if len(content) > MAX_PENDING_CONTENT_CHARS:
        raise ValidationError("pending input content too long")
    return content


@dataclass(frozen=True, slots=True)
class PendingInput:
    session_id: str
    content: str
    user_id: str = ""
    id: str = field(default_factory=new_id)
    attachment_ids: tuple[str, ...] = ()
    injection_mode: InjectionMode = InjectionMode.NEXT_ITER
    status: PendingStatus = PendingStatus.QUEUED
    consumed_by_turn_id: str | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None

    def __post_init__(self) -> None:
        validate_content(self.content)
        if not isinstance(self.injection_mode, InjectionMode):
            object.__setattr__(self, "injection_mode", InjectionMode(self.injection_mode))
        if not isinstance(self.status, PendingStatus):
            object.__setattr__(self, "status", PendingStatus(self.status))
        object.__setattr__(self, "attachment_ids", tuple(self.attachment_ids))
