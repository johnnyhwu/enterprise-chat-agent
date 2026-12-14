"""Phase 2 Always-On domain value objects (pure Python, zero framework deps, spec §21)."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Any

from agent_harness.domain.common import utcnow
from agent_harness.domain.errors import ValidationError


class RunMode(StrEnum):
    """Execution mode for a single Run (spec §21.2)."""

    INTERACTIVE = "interactive"
    BACKGROUND = "background"


class SessionPolicy(StrEnum):
    """Whether a triggered timer opens a fresh session or reuses the originating one."""

    NEW_SESSION = "new_session"
    REUSE_SESSION = "reuse_session"


class TimerKind(StrEnum):
    CRON = "cron"
    FOLLOW_UP = "follow_up"


class TimerStatus(StrEnum):
    ACTIVE = "active"
    PAUSED = "paused"
    PAUSED_REAUTH_REQUIRED = "paused_reauth_required"
    COMPLETED = "completed"
    CANCELLED = "cancelled"


class InboxEventStatus(StrEnum):
    PENDING = "pending"
    PROCESSING = "processing"
    DONE = "done"
    FAILED = "failed"


class OutboxStatus(StrEnum):
    PENDING = "pending"
    DELIVERED = "delivered"
    DEFERRED = "deferred"
    FAILED = "failed"


class MemoryType(StrEnum):
    """Four-category structured long-term memory taxonomy (spec §21.4)."""

    INSTRUCTION = "instruction"
    NOTE = "note"
    TASK_PROGRESS = "task_progress"
    NOTIFICATION_LOG = "notification_log"


def build_timer_aad(user_id: str, timer_id: str) -> str:
    """Deterministic AEAD Additional Authenticated Data binding ciphertext to tenant+timer."""
    if not user_id or not timer_id:
        raise ValidationError("user_id and timer_id are required to build AAD")
    return f"{user_id}:{timer_id}"


@dataclass(frozen=True, slots=True)
class EncryptedTokenBlob:
    """AES-256-GCM AEAD encrypted credential blob (never plaintext at rest)."""

    ciphertext: bytes
    nonce: bytes
    key_version: str = "v1"

    def __post_init__(self) -> None:
        if not self.ciphertext:
            raise ValidationError("encrypted ciphertext must be non-empty")
        if len(self.nonce) != 12:
            raise ValidationError("AES-GCM nonce must be exactly 12 bytes")
        if not self.key_version:
            raise ValidationError("key_version must be non-empty")


@dataclass(frozen=True, slots=True)
class InboxEvent:
    """Durable deduplicated inbound event (spec §21.2)."""

    id: str
    user_id: str
    source: str  # e.g. "ui", "cron", "follow_up", "hitl", "webhook"
    external_event_id: str
    payload: Mapping[str, Any] = field(default_factory=dict)
    session_id: str | None = None
    run_mode: RunMode = RunMode.INTERACTIVE
    timer_id: str | None = None
    status: InboxEventStatus = InboxEventStatus.PENDING
    error_message: str | None = None
    created_at: datetime = field(default_factory=utcnow)
    processed_at: datetime | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.run_mode, RunMode):
            object.__setattr__(self, "run_mode", RunMode(self.run_mode))
        if not isinstance(self.status, InboxEventStatus):
            object.__setattr__(self, "status", InboxEventStatus(self.status))
        if not self.source or not self.external_event_id:
            raise ValidationError("InboxEvent requires non-empty source and external_event_id")


@dataclass(frozen=True, slots=True)
class TimerSpec:
    """User- or agent-scheduled recurring cron or one-shot follow-up alarm (spec §21.2)."""

    id: str
    user_id: str
    kind: TimerKind
    name: str
    prompt: str
    next_run_at: datetime
    session_policy: SessionPolicy | None = None
    session_id: str | None = None
    cron_expr: str | None = None
    status: TimerStatus = TimerStatus.ACTIVE
    encrypted_token: EncryptedTokenBlob | None = None
    metadata: Mapping[str, Any] = field(default_factory=dict)
    created_at: datetime = field(default_factory=utcnow)
    updated_at: datetime = field(default_factory=utcnow)
    last_run_at: datetime | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.kind, TimerKind):
            object.__setattr__(self, "kind", TimerKind(self.kind))
        if not isinstance(self.status, TimerStatus):
            object.__setattr__(self, "status", TimerStatus(self.status))
        if self.session_policy is None:
            default_policy = (
                SessionPolicy.NEW_SESSION
                if self.kind is TimerKind.CRON
                else SessionPolicy.REUSE_SESSION
            )
            object.__setattr__(self, "session_policy", default_policy)
        elif not isinstance(self.session_policy, SessionPolicy):
            object.__setattr__(self, "session_policy", SessionPolicy(self.session_policy))
        if self.kind is TimerKind.CRON and not (self.cron_expr and self.cron_expr.strip()):
            raise ValidationError("cron timer requires a non-empty cron_expr")
        if not self.name.strip():
            raise ValidationError("timer name must be non-empty")
        if not self.prompt.strip():
            raise ValidationError("timer prompt must be non-empty")

    @property
    def effective_session_policy(self) -> SessionPolicy:
        assert self.session_policy is not None
        return self.session_policy


@dataclass(frozen=True, slots=True)
class OutboxNotification:
    """Background-mode outbound notification (spec §21.2)."""

    id: str
    user_id: str
    title: str
    body: str
    idempotency_key: str
    session_id: str | None = None
    timer_id: str | None = None
    channel: str = "ui"
    priority: str = "normal"
    status: OutboxStatus = OutboxStatus.PENDING
    quiet_until: datetime | None = None
    created_at: datetime = field(default_factory=utcnow)
    delivered_at: datetime | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.status, OutboxStatus):
            object.__setattr__(self, "status", OutboxStatus(self.status))
        if not self.title.strip() or not self.body.strip():
            raise ValidationError("OutboxNotification requires non-empty title and body")
        if not self.idempotency_key.strip():
            raise ValidationError("OutboxNotification requires non-empty idempotency_key")


@dataclass(frozen=True, slots=True)
class StructuredMemoryEntry:
    """Unified structured long-term memory row with supersession chain (spec §21.4)."""

    id: str
    user_id: str
    memory_type: MemoryType
    category: str
    content: str
    updated_at: datetime
    topic_key: str | None = None
    superseded_by_id: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.memory_type, MemoryType):
            object.__setattr__(self, "memory_type", MemoryType(self.memory_type))
