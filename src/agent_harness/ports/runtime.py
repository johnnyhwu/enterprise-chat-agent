"""Background task runtime, Event Inbox, Timers, Outbox & Token Cipher ports (Phase 2, spec §21)."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import datetime
from typing import Any, Protocol, runtime_checkable

from agent_harness.domain.auth import AuthContext
from agent_harness.domain.execution import TaskHandle
from agent_harness.domain.runtime import (
    EncryptedTokenBlob,
    InboxEvent,
    OutboxNotification,
    TimerSpec,
    TimerStatus,
)


@runtime_checkable
class TaskRuntimePort(Protocol):
    """Durable workflow execution runtime (Phase 2: DBOSRuntimeAdapter)."""

    async def submit(
        self,
        auth: AuthContext,
        task_name: str,
        payload: Mapping[str, Any],
        *,
        idempotency_key: str | None = None,
    ) -> TaskHandle: ...

    async def get(self, auth: AuthContext, task_id: str) -> TaskHandle: ...

    async def cancel(self, auth: AuthContext, task_id: str) -> TaskHandle: ...

    async def run_step(
        self,
        auth: AuthContext,
        workflow_id: str,
        step_name: str,
        fn: Callable[[], Awaitable[Any]],
    ) -> Any: ...


@runtime_checkable
class TokenCipherPort(Protocol):
    """AEAD encryption for persisted background credentials (AES-256-GCM + AAD)."""

    def encrypt(self, plaintext: str, *, aad: str) -> EncryptedTokenBlob: ...

    def decrypt(self, blob: EncryptedTokenBlob, *, aad: str) -> str: ...


@runtime_checkable
class EventInboxPort(Protocol):
    """Unified deduplicated event inbox with single-active-worker batching (spec §21.2)."""

    async def enqueue(self, auth: AuthContext, event: InboxEvent) -> tuple[InboxEvent, bool]:
        """Idempotently persist an event. Returns ``(event, inserted)`` where ``inserted=False``
        means ``(user_id, source, external_event_id)`` already existed."""
        ...

    async def claim_batch(
        self,
        auth: AuthContext,
        *,
        session_id: str | None = None,
        limit: int = 20,
    ) -> list[InboxEvent]:
        """Atomically claim pending events for a single active worker (returns empty if another
        worker already holds the lock for this scope)."""
        ...

    async def mark_done(self, auth: AuthContext, event_ids: Sequence[str]) -> None: ...

    async def mark_failed(
        self, auth: AuthContext, event_ids: Sequence[str], error_message: str
    ) -> None: ...

    async def list_events(
        self, auth: AuthContext, *, session_id: str | None = None, limit: int = 50
    ) -> list[InboxEvent]: ...


@runtime_checkable
class TimerStorePort(Protocol):
    """Cron & one-shot follow-up timer store with RLS and encrypted SSO tokens (spec §21.2)."""

    def next_cron_time(self, cron_expr: str, *, base: datetime | None = None) -> datetime:
        """Validate a 5-field cron expression and return its next UTC fire time."""
        ...

    async def create(self, auth: AuthContext, timer: TimerSpec) -> TimerSpec: ...

    async def get(self, auth: AuthContext, timer_id: str) -> TimerSpec: ...

    async def list_timers(
        self, auth: AuthContext, *, active_only: bool = False
    ) -> list[TimerSpec]: ...

    async def claim_due(
        self,
        *,
        now: datetime | None = None,
        limit: int = 50,
        user_id: str | None = None,
    ) -> list[TimerSpec]:
        """System scheduler poll: return active timers whose ``next_run_at <= now``.

        When ``user_id`` is provided, only that tenant's due timers are claimed/leased.
        """
        ...

    async def update_status(
        self,
        auth: AuthContext,
        timer_id: str,
        status: TimerStatus,
        *,
        next_run_at: datetime | None = None,
        last_run_at: datetime | None = None,
        expected_status: TimerStatus | None = None,
    ) -> TimerSpec: ...

    async def advance_after_fire(
        self, auth: AuthContext, timer_id: str, *, fired_at: datetime
    ) -> TimerSpec:
        """Advance a cron timer to its next fire time, or mark a one-shot follow-up completed."""
        ...

    async def refresh_user_tokens(
        self, auth: AuthContext, *, resume_reauth_paused: bool = True
    ) -> int:
        """Re-encrypt stored SSO tokens for this user's active/paused timers after UI re-login."""
        ...

    async def delete(self, auth: AuthContext, timer_id: str) -> bool: ...


@runtime_checkable
class OutboxPort(Protocol):
    """Background outbound notification outbox with quiet hours & idempotency (spec §21.2)."""

    async def enqueue(
        self, auth: AuthContext, notification: OutboxNotification
    ) -> tuple[OutboxNotification, bool]: ...

    async def list_notifications(
        self, auth: AuthContext, *, unread_only: bool = False, limit: int = 50
    ) -> list[OutboxNotification]: ...

    async def mark_delivered(self, auth: AuthContext, notification_ids: Sequence[str]) -> int: ...


@runtime_checkable
class EventTriagePort(Protocol):
    """Optional external System-1 noise triage port (Future Work / zero core coupling)."""

    async def should_wake(self, auth: AuthContext, event: InboxEvent) -> bool: ...
