"""Phase 2 Always-On PostgreSQL & InMemory stores: Event Inbox, Timers, Outbox (spec §21.2).

Every tenant query runs inside ``tenant_transaction`` (PostgreSQL RLS) and validates
``auth: AuthContext``. Timers persist SSO tokens strictly encrypted via ``TokenCipherPort``.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

from agent_harness.adapters.outbound._common import require_auth, tenant_transaction
from agent_harness.domain.auth import AuthContext
from agent_harness.domain.common import is_uuid, utcnow
from agent_harness.domain.errors import NotFoundError, SessionNotFoundError, ValidationError
from agent_harness.domain.runtime import (
    EncryptedTokenBlob,
    InboxEvent,
    InboxEventStatus,
    OutboxNotification,
    OutboxStatus,
    RunMode,
    SessionPolicy,
    TimerKind,
    TimerSpec,
    TimerStatus,
    build_timer_aad,
)
from agent_harness.ports.runtime import TokenCipherPort

__all__ = [
    "InMemoryEventInboxAdapter",
    "InMemoryOutboxAdapter",
    "InMemoryTimerStoreAdapter",
    "PgEventInboxAdapter",
    "PgOutboxAdapter",
    "PgTimerStoreAdapter",
    "compute_next_cron_run",
]


def compute_next_cron_run(cron_expr: str, *, base: datetime | None = None) -> datetime:
    """Compute the next UTC fire time for a 5-field cron expression."""
    from croniter import croniter

    ref = base or utcnow()
    if ref.tzinfo is None:
        ref = ref.replace(tzinfo=UTC)
    try:
        itr = croniter(cron_expr, ref)
        nxt = itr.get_next(datetime)
    except Exception as exc:
        raise ValidationError(f"invalid cron expression {cron_expr!r}: {exc}") from exc
    return nxt if nxt.tzinfo is not None else nxt.replace(tzinfo=UTC)


def _decode_json(raw: Any) -> dict[str, Any]:
    if raw is None:
        return {}
    if isinstance(raw, Mapping):
        return dict(raw)
    if isinstance(raw, str):
        parsed = json.loads(raw)
        return dict(parsed) if isinstance(parsed, Mapping) else {}
    return {}


#: PostgreSQL ``foreign_key_violation`` (asyncpg ``ForeignKeyViolationError.sqlstate``)
_FK_VIOLATION_SQLSTATE = "23503"

#: how long a timer handed out by ``claim_due`` stays invisible to other ticks; the
#: worker's ``advance_after_fire`` / pause overwrites it, a crashed worker's timer
#: becomes due again once it expires (natural retry with back-off)
DEFAULT_TIMER_CLAIM_LEASE_SECONDS = 300.0


def _is_fk_violation(exc: BaseException) -> bool:
    return getattr(exc, "sqlstate", None) == _FK_VIOLATION_SQLSTATE


def _fk_not_found(exc: BaseException) -> NotFoundError:
    """Map an FK violation to a domain not-found (never a raw 500 / existence oracle)."""
    constraint = str(getattr(exc, "constraint_name", "") or "")
    if "timer" in constraint:
        return NotFoundError("timer not found")
    return SessionNotFoundError("session not found")


async def _assert_session_owned(conn: Any, auth: AuthContext, session_id: str | None) -> None:
    """Referential checks bypass RLS: verify the caller owns ``session_id`` explicitly so a
    foreign or unknown session surfaces identically as ``SessionNotFoundError``."""
    if session_id is None:
        return
    if not is_uuid(session_id):
        raise SessionNotFoundError("session not found")
    owned = await conn.fetchval(
        "SELECT EXISTS(SELECT 1 FROM sessions WHERE id = $1::uuid AND user_id = $2)",
        session_id,
        auth.user_id,
    )
    if not owned:
        raise SessionNotFoundError("session not found")


@asynccontextmanager
async def _scheduler_transaction(pool: Any):
    """System-level scheduler transaction allowed by ``rls_agent_timers`` policy."""
    async with pool.acquire() as conn, conn.transaction():
        await conn.execute("SELECT set_config('app.system_scheduler', '1', true)")
        yield conn


# =============================================================================================
# 1. Event Inbox (InMemory + PostgreSQL RLS)
# =============================================================================================


class InMemoryEventInboxAdapter:
    """In-memory ``EventInboxPort`` with dedup and single-active-worker lock."""

    def __init__(self) -> None:
        self._events: dict[str, InboxEvent] = {}
        self._dedup: dict[tuple[str, str, str], str] = {}
        self._active_scopes: set[tuple[str, str | None]] = set()
        self._lock = asyncio.Lock()

    async def enqueue(self, auth: AuthContext, event: InboxEvent) -> tuple[InboxEvent, bool]:
        require_auth(auth)
        if event.user_id != auth.user_id:
            raise ValidationError("event user_id must match auth.user_id")
        key = (auth.user_id, event.source, event.external_event_id)
        async with self._lock:
            existing_id = self._dedup.get(key)
            if existing_id is not None:
                return self._events[existing_id], False
            self._events[event.id] = event
            self._dedup[key] = event.id
            return event, True

    async def claim_batch(
        self,
        auth: AuthContext,
        *,
        session_id: str | None = None,
        limit: int = 20,
    ) -> list[InboxEvent]:
        require_auth(auth)
        scope = (auth.user_id, session_id)
        async with self._lock:
            if scope in self._active_scopes:
                return []
            pending = [
                e
                for e in self._events.values()
                if e.user_id == auth.user_id
                and e.session_id == session_id
                and e.status is InboxEventStatus.PENDING
            ]
            pending.sort(key=lambda e: (e.created_at, e.id))
            batch = pending[:limit]
            if not batch:
                return []
            self._active_scopes.add(scope)
            claimed: list[InboxEvent] = []
            for ev in batch:
                upd = replace(ev, status=InboxEventStatus.PROCESSING)
                self._events[ev.id] = upd
                claimed.append(upd)
            return claimed

    async def mark_done(self, auth: AuthContext, event_ids: Sequence[str]) -> None:
        require_auth(auth)
        now = utcnow()
        async with self._lock:
            scopes: set[tuple[str, str | None]] = set()
            for eid in event_ids:
                ev = self._events.get(eid)
                if ev is not None and ev.user_id == auth.user_id:
                    self._events[eid] = replace(ev, status=InboxEventStatus.DONE, processed_at=now)
                    scopes.add((auth.user_id, ev.session_id))
            for scope in scopes:
                self._active_scopes.discard(scope)

    async def mark_failed(
        self, auth: AuthContext, event_ids: Sequence[str], error_message: str
    ) -> None:
        require_auth(auth)
        now = utcnow()
        async with self._lock:
            scopes: set[tuple[str, str | None]] = set()
            for eid in event_ids:
                ev = self._events.get(eid)
                if ev is not None and ev.user_id == auth.user_id:
                    self._events[eid] = replace(
                        ev,
                        status=InboxEventStatus.FAILED,
                        error_message=error_message,
                        processed_at=now,
                    )
                    scopes.add((auth.user_id, ev.session_id))
            for scope in scopes:
                self._active_scopes.discard(scope)

    async def list_events(
        self, auth: AuthContext, *, session_id: str | None = None, limit: int = 50
    ) -> list[InboxEvent]:
        require_auth(auth)
        rows = [
            e
            for e in self._events.values()
            if e.user_id == auth.user_id and (session_id is None or e.session_id == session_id)
        ]
        rows.sort(key=lambda e: (e.created_at, e.id), reverse=True)
        return rows[:limit]


def _row_to_inbox(row: Mapping[str, Any]) -> InboxEvent:
    return InboxEvent(
        id=str(row["id"]),
        user_id=row["user_id"],
        session_id=str(row["session_id"]) if row["session_id"] is not None else None,
        source=row["source"],
        external_event_id=row["external_event_id"],
        run_mode=RunMode(row["run_mode"]),
        timer_id=str(row["timer_id"]) if row["timer_id"] is not None else None,
        payload=_decode_json(row["payload"]),
        status=InboxEventStatus(row["status"]),
        error_message=row["error_message"],
        created_at=row["created_at"],
        processed_at=row["processed_at"],
    )


class PgEventInboxAdapter:
    """PostgreSQL RLS ``EventInboxPort`` with unique dedup and SKIP LOCKED single worker."""

    def __init__(self, pool: Any) -> None:
        self._pool = pool

    async def enqueue(self, auth: AuthContext, event: InboxEvent) -> tuple[InboxEvent, bool]:
        require_auth(auth)
        if event.user_id != auth.user_id:
            raise ValidationError("event user_id must match auth.user_id")
        async with tenant_transaction(self._pool, auth) as conn:
            await _assert_session_owned(conn, auth, event.session_id)
            try:
                row = await conn.fetchrow(
                    """
                    INSERT INTO agent_event_inbox
                        (id, user_id, session_id, source, external_event_id, run_mode,
                         timer_id, payload, status)
                    VALUES ($1, $2, $3, $4, $5, $6, $7, $8::jsonb, $9)
                    ON CONFLICT (user_id, source, external_event_id) DO NOTHING
                    RETURNING id, user_id, session_id, source, external_event_id, run_mode,
                              timer_id, payload, status, error_message, created_at, processed_at
                    """,
                    event.id,
                    auth.user_id,
                    event.session_id,
                    event.source,
                    event.external_event_id,
                    event.run_mode.value,
                    event.timer_id,
                    json.dumps(dict(event.payload)),
                    event.status.value,
                )
            except Exception as exc:
                if _is_fk_violation(exc):
                    raise _fk_not_found(exc) from exc
                raise
            if row is not None:
                return _row_to_inbox(row), True
            existing = await conn.fetchrow(
                """
                SELECT id, user_id, session_id, source, external_event_id, run_mode,
                       timer_id, payload, status, error_message, created_at, processed_at
                FROM agent_event_inbox
                WHERE user_id = $1 AND source = $2 AND external_event_id = $3
                """,
                auth.user_id,
                event.source,
                event.external_event_id,
            )
        return _row_to_inbox(existing), False

    async def claim_batch(
        self,
        auth: AuthContext,
        *,
        session_id: str | None = None,
        limit: int = 20,
    ) -> list[InboxEvent]:
        require_auth(auth)
        async with tenant_transaction(self._pool, auth) as conn:
            # Serialise claimers of the same (user, session) for the whole transaction:
            # without it two workers can both read ``busy = false`` (READ COMMITTED) and
            # SKIP LOCKED hands each a disjoint batch -> two concurrent runs per session.
            await conn.execute(
                "SELECT pg_advisory_xact_lock(hashtext($1))",
                f"{auth.user_id}:{session_id or ''}",
            )
            # Single-active-worker guard: if any row for this (user, session) is already
            # processing, return empty so no concurrent worker races on the same session.
            busy = await conn.fetchval(
                """
                SELECT EXISTS(
                    SELECT 1 FROM agent_event_inbox
                    WHERE user_id = $1
                      AND session_id IS NOT DISTINCT FROM $2::uuid
                      AND status = 'processing'
                )
                """,
                auth.user_id,
                session_id,
            )
            if busy:
                return []
            rows = await conn.fetch(
                """
                WITH picked AS (
                    SELECT id FROM agent_event_inbox
                    WHERE user_id = $1
                      AND session_id IS NOT DISTINCT FROM $2::uuid
                      AND status = 'pending'
                    ORDER BY created_at ASC, id ASC
                    LIMIT $3
                    FOR UPDATE SKIP LOCKED
                )
                UPDATE agent_event_inbox e
                SET status = 'processing'
                FROM picked
                WHERE e.id = picked.id
                RETURNING e.id, e.user_id, e.session_id, e.source, e.external_event_id,
                          e.run_mode, e.timer_id, e.payload, e.status, e.error_message,
                          e.created_at, e.processed_at
                """,
                auth.user_id,
                session_id,
                limit,
            )
        return [_row_to_inbox(r) for r in rows]

    async def mark_done(self, auth: AuthContext, event_ids: Sequence[str]) -> None:
        if not event_ids:
            return
        async with tenant_transaction(self._pool, auth) as conn:
            await conn.execute(
                """
                UPDATE agent_event_inbox
                SET status = 'done', processed_at = now()
                WHERE user_id = $1 AND id = ANY($2::uuid[])
                """,
                auth.user_id,
                list(event_ids),
            )

    async def mark_failed(
        self, auth: AuthContext, event_ids: Sequence[str], error_message: str
    ) -> None:
        if not event_ids:
            return
        async with tenant_transaction(self._pool, auth) as conn:
            await conn.execute(
                """
                UPDATE agent_event_inbox
                SET status = 'failed', error_message = $3, processed_at = now()
                WHERE user_id = $1 AND id = ANY($2::uuid[])
                """,
                auth.user_id,
                list(event_ids),
                error_message[:2000],
            )

    async def list_events(
        self, auth: AuthContext, *, session_id: str | None = None, limit: int = 50
    ) -> list[InboxEvent]:
        async with tenant_transaction(self._pool, auth) as conn:
            if session_id is None:
                rows = await conn.fetch(
                    """
                    SELECT id, user_id, session_id, source, external_event_id, run_mode,
                           timer_id, payload, status, error_message, created_at, processed_at
                    FROM agent_event_inbox
                    WHERE user_id = $1
                    ORDER BY created_at DESC, id DESC
                    LIMIT $2
                    """,
                    auth.user_id,
                    limit,
                )
            else:
                rows = await conn.fetch(
                    """
                    SELECT id, user_id, session_id, source, external_event_id, run_mode,
                           timer_id, payload, status, error_message, created_at, processed_at
                    FROM agent_event_inbox
                    WHERE user_id = $1 AND session_id = $2::uuid
                    ORDER BY created_at DESC, id DESC
                    LIMIT $3
                    """,
                    auth.user_id,
                    session_id,
                    limit,
                )
        return [_row_to_inbox(r) for r in rows]


# =============================================================================================
# 2. Timers (InMemory + PostgreSQL RLS with AES-256-GCM encrypted SSO tokens)
# =============================================================================================


def _encrypt_if_present(
    cipher: TokenCipherPort | None, auth: AuthContext, timer: TimerSpec
) -> EncryptedTokenBlob | None:
    if timer.encrypted_token is not None:
        return timer.encrypted_token
    if cipher is not None and auth.sso_token:
        aad = build_timer_aad(auth.user_id, timer.id)
        return cipher.encrypt(auth.sso_token, aad=aad)
    return None


class InMemoryTimerStoreAdapter:
    """In-memory ``TimerStorePort`` for fast unit tests."""

    def __init__(
        self,
        cipher: TokenCipherPort | None = None,
        *,
        claim_lease_seconds: float = DEFAULT_TIMER_CLAIM_LEASE_SECONDS,
    ) -> None:
        self._cipher = cipher
        self._claim_lease_seconds = claim_lease_seconds
        self._timers: dict[str, TimerSpec] = {}
        self._lock = asyncio.Lock()

    def next_cron_time(self, cron_expr: str, *, base: datetime | None = None) -> datetime:
        return compute_next_cron_run(cron_expr, base=base)

    async def create(self, auth: AuthContext, timer: TimerSpec) -> TimerSpec:
        require_auth(auth)
        if timer.user_id != auth.user_id:
            raise ValidationError("timer user_id must match auth.user_id")
        blob = _encrypt_if_present(self._cipher, auth, timer)
        stored = replace(timer, encrypted_token=blob)
        async with self._lock:
            self._timers[stored.id] = stored
        return stored

    async def get(self, auth: AuthContext, timer_id: str) -> TimerSpec:
        require_auth(auth)
        t = self._timers.get(timer_id)
        if t is None or t.user_id != auth.user_id:
            raise NotFoundError(f"timer not found: {timer_id}")
        return t

    async def list_timers(self, auth: AuthContext, *, active_only: bool = False) -> list[TimerSpec]:
        require_auth(auth)
        rows = [
            t
            for t in self._timers.values()
            if t.user_id == auth.user_id and (not active_only or t.status is TimerStatus.ACTIVE)
        ]
        rows.sort(key=lambda t: (t.created_at, t.id), reverse=True)
        return rows

    async def claim_due(
        self,
        *,
        now: datetime | None = None,
        limit: int = 50,
        user_id: str | None = None,
    ) -> list[TimerSpec]:
        ref = now or utcnow()
        lease_until = ref + timedelta(seconds=self._claim_lease_seconds)
        async with self._lock:
            due = [
                t
                for t in self._timers.values()
                if t.status is TimerStatus.ACTIVE
                and t.next_run_at <= ref
                and (user_id is None or t.user_id == user_id)
            ]
            due.sort(key=lambda t: (t.next_run_at, t.id))
            claimed = due[:limit]
            for t in claimed:
                self._timers[t.id] = replace(t, next_run_at=lease_until, updated_at=ref)
            return claimed

    async def update_status(
        self,
        auth: AuthContext,
        timer_id: str,
        status: TimerStatus,
        *,
        next_run_at: datetime | None = None,
        last_run_at: datetime | None = None,
        expected_status: TimerStatus | None = None,
    ) -> TimerSpec:
        require_auth(auth)
        async with self._lock:
            t = self._timers.get(timer_id)
            if t is None or t.user_id != auth.user_id:
                raise NotFoundError(f"timer not found: {timer_id}")
            if expected_status is not None and t.status is not expected_status:
                return t
            if (
                t.status in (TimerStatus.CANCELLED, TimerStatus.COMPLETED)
                and status is not t.status
            ):
                return t
            upd = replace(
                t,
                status=status,
                next_run_at=next_run_at if next_run_at is not None else t.next_run_at,
                last_run_at=last_run_at if last_run_at is not None else t.last_run_at,
                updated_at=utcnow(),
                encrypted_token=None if status is TimerStatus.CANCELLED else t.encrypted_token,
            )
            self._timers[timer_id] = upd
            return upd

    async def advance_after_fire(
        self, auth: AuthContext, timer_id: str, *, fired_at: datetime
    ) -> TimerSpec:
        t = await self.get(auth, timer_id)
        if t.status is not TimerStatus.ACTIVE:
            return t
        if t.kind is TimerKind.CRON and t.cron_expr:
            nxt = compute_next_cron_run(t.cron_expr, base=fired_at)
            return await self.update_status(
                auth,
                timer_id,
                TimerStatus.ACTIVE,
                next_run_at=nxt,
                last_run_at=fired_at,
                expected_status=TimerStatus.ACTIVE,
            )
        return await self.update_status(
            auth,
            timer_id,
            TimerStatus.COMPLETED,
            last_run_at=fired_at,
            expected_status=TimerStatus.ACTIVE,
        )

    async def refresh_user_tokens(
        self, auth: AuthContext, *, resume_reauth_paused: bool = True
    ) -> int:
        require_auth(auth)
        if not auth.sso_token or self._cipher is None:
            return 0
        updated = 0
        async with self._lock:
            for tid, t in list(self._timers.items()):
                if t.user_id != auth.user_id:
                    continue
                if t.status not in (
                    TimerStatus.ACTIVE,
                    TimerStatus.PAUSED_REAUTH_REQUIRED,
                ):
                    continue
                aad = build_timer_aad(auth.user_id, tid)
                blob = self._cipher.encrypt(auth.sso_token, aad=aad)
                new_status = (
                    TimerStatus.ACTIVE
                    if (resume_reauth_paused and t.status is TimerStatus.PAUSED_REAUTH_REQUIRED)
                    else t.status
                )
                self._timers[tid] = replace(
                    t, encrypted_token=blob, status=new_status, updated_at=utcnow()
                )
                updated += 1
        return updated

    async def delete(self, auth: AuthContext, timer_id: str) -> bool:
        require_auth(auth)
        async with self._lock:
            t = self._timers.get(timer_id)
            if t is None or t.user_id != auth.user_id:
                return False
            del self._timers[timer_id]
            return True


def _row_to_timer(row: Mapping[str, Any]) -> TimerSpec:
    blob: EncryptedTokenBlob | None = None
    if row["token_ciphertext"] is not None and row["token_nonce"] is not None:
        blob = EncryptedTokenBlob(
            ciphertext=bytes(row["token_ciphertext"]),
            nonce=bytes(row["token_nonce"]),
            key_version=row["token_key_version"] or "v1",
        )
    return TimerSpec(
        id=str(row["id"]),
        user_id=row["user_id"],
        kind=TimerKind(row["kind"]),
        name=row["name"],
        prompt=row["prompt"],
        cron_expr=row["cron_expr"],
        session_policy=SessionPolicy(row["session_policy"]),
        session_id=str(row["session_id"]) if row["session_id"] is not None else None,
        status=TimerStatus(row["status"]),
        next_run_at=row["next_run_at"],
        last_run_at=row["last_run_at"],
        encrypted_token=blob,
        metadata=_decode_json(row["metadata"]),
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


class PgTimerStoreAdapter:
    """PostgreSQL RLS ``TimerStorePort`` with AES-256-GCM encrypted SSO tokens."""

    def __init__(
        self,
        pool: Any,
        cipher: TokenCipherPort | None = None,
        *,
        claim_lease_seconds: float = DEFAULT_TIMER_CLAIM_LEASE_SECONDS,
    ) -> None:
        self._pool = pool
        self._cipher = cipher
        self._claim_lease_seconds = claim_lease_seconds

    def next_cron_time(self, cron_expr: str, *, base: datetime | None = None) -> datetime:
        return compute_next_cron_run(cron_expr, base=base)

    async def create(self, auth: AuthContext, timer: TimerSpec) -> TimerSpec:
        require_auth(auth)
        if timer.user_id != auth.user_id:
            raise ValidationError("timer user_id must match auth.user_id")
        blob = _encrypt_if_present(self._cipher, auth, timer)
        async with tenant_transaction(self._pool, auth) as conn:
            await _assert_session_owned(conn, auth, timer.session_id)
            try:
                row = await conn.fetchrow(
                    """
                    INSERT INTO agent_timers
                        (id, user_id, kind, name, prompt, cron_expr, session_policy, session_id,
                         status, next_run_at, token_ciphertext, token_nonce, token_key_version, metadata)
                    VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14::jsonb)
                    RETURNING id, user_id, kind, name, prompt, cron_expr, session_policy, session_id,
                              status, next_run_at, last_run_at, token_ciphertext, token_nonce,
                              token_key_version, metadata, created_at, updated_at
                    """,
                    timer.id,
                    auth.user_id,
                    timer.kind.value,
                    timer.name,
                    timer.prompt,
                    timer.cron_expr,
                    timer.effective_session_policy.value,
                    timer.session_id,
                    timer.status.value,
                    timer.next_run_at,
                    blob.ciphertext if blob else None,
                    blob.nonce if blob else None,
                    blob.key_version if blob else None,
                    json.dumps(dict(timer.metadata)),
                )
            except Exception as exc:
                if _is_fk_violation(exc):
                    raise _fk_not_found(exc) from exc
                raise
        return _row_to_timer(row)

    async def get(self, auth: AuthContext, timer_id: str) -> TimerSpec:
        async with tenant_transaction(self._pool, auth) as conn:
            row = await conn.fetchrow(
                """
                SELECT id, user_id, kind, name, prompt, cron_expr, session_policy, session_id,
                       status, next_run_at, last_run_at, token_ciphertext, token_nonce,
                       token_key_version, metadata, created_at, updated_at
                FROM agent_timers
                WHERE user_id = $1 AND id = $2::uuid
                """,
                auth.user_id,
                timer_id,
            )
        if row is None:
            raise NotFoundError(f"timer not found: {timer_id}")
        return _row_to_timer(row)

    async def list_timers(self, auth: AuthContext, *, active_only: bool = False) -> list[TimerSpec]:
        async with tenant_transaction(self._pool, auth) as conn:
            if active_only:
                rows = await conn.fetch(
                    """
                    SELECT id, user_id, kind, name, prompt, cron_expr, session_policy, session_id,
                           status, next_run_at, last_run_at, token_ciphertext, token_nonce,
                           token_key_version, metadata, created_at, updated_at
                    FROM agent_timers
                    WHERE user_id = $1 AND status = 'active'
                    ORDER BY created_at DESC, id DESC
                    """,
                    auth.user_id,
                )
            else:
                rows = await conn.fetch(
                    """
                    SELECT id, user_id, kind, name, prompt, cron_expr, session_policy, session_id,
                           status, next_run_at, last_run_at, token_ciphertext, token_nonce,
                           token_key_version, metadata, created_at, updated_at
                    FROM agent_timers
                    WHERE user_id = $1
                    ORDER BY created_at DESC, id DESC
                    """,
                    auth.user_id,
                )
        return [_row_to_timer(r) for r in rows]

    async def claim_due(
        self,
        *,
        now: datetime | None = None,
        limit: int = 50,
        user_id: str | None = None,
    ) -> list[TimerSpec]:
        ref = now or utcnow()
        lease_until = ref + timedelta(seconds=self._claim_lease_seconds)
        async with _scheduler_transaction(self._pool) as conn:
            if user_id is None:
                rows = await conn.fetch(
                    """
                    WITH due AS (
                        SELECT id, next_run_at
                        FROM agent_timers
                        WHERE status = 'active' AND next_run_at <= $1
                        ORDER BY next_run_at ASC, id ASC
                        LIMIT $2
                        FOR UPDATE SKIP LOCKED
                    )
                    UPDATE agent_timers t
                    SET next_run_at = $3, updated_at = now()
                    FROM due
                    WHERE t.id = due.id
                    RETURNING t.id, t.user_id, t.kind, t.name, t.prompt, t.cron_expr,
                              t.session_policy, t.session_id, t.status, due.next_run_at,
                              t.last_run_at, t.token_ciphertext, t.token_nonce,
                              t.token_key_version, t.metadata, t.created_at, t.updated_at
                    """,
                    ref,
                    limit,
                    lease_until,
                )
            else:
                rows = await conn.fetch(
                    """
                    WITH due AS (
                        SELECT id, next_run_at
                        FROM agent_timers
                        WHERE status = 'active' AND next_run_at <= $1 AND user_id = $4
                        ORDER BY next_run_at ASC, id ASC
                        LIMIT $2
                        FOR UPDATE SKIP LOCKED
                    )
                    UPDATE agent_timers t
                    SET next_run_at = $3, updated_at = now()
                    FROM due
                    WHERE t.id = due.id
                    RETURNING t.id, t.user_id, t.kind, t.name, t.prompt, t.cron_expr,
                              t.session_policy, t.session_id, t.status, due.next_run_at,
                              t.last_run_at, t.token_ciphertext, t.token_nonce,
                              t.token_key_version, t.metadata, t.created_at, t.updated_at
                    """,
                    ref,
                    limit,
                    lease_until,
                    user_id,
                )
        timers = [_row_to_timer(r) for r in rows]
        timers.sort(key=lambda t: (t.next_run_at, t.id))
        return timers

    async def update_status(
        self,
        auth: AuthContext,
        timer_id: str,
        status: TimerStatus,
        *,
        next_run_at: datetime | None = None,
        last_run_at: datetime | None = None,
        expected_status: TimerStatus | None = None,
    ) -> TimerSpec:
        clear_token = status is TimerStatus.CANCELLED
        expected_val = expected_status.value if expected_status is not None else None
        async with tenant_transaction(self._pool, auth) as conn:
            row = await conn.fetchrow(
                """
                UPDATE agent_timers
                SET status = $3,
                    next_run_at = COALESCE($4, next_run_at),
                    last_run_at = COALESCE($5, last_run_at),
                    token_ciphertext = CASE WHEN $6 THEN NULL ELSE token_ciphertext END,
                    token_nonce = CASE WHEN $6 THEN NULL ELSE token_nonce END,
                    token_key_version = CASE WHEN $6 THEN NULL ELSE token_key_version END,
                    updated_at = now()
                WHERE user_id = $1 AND id = $2::uuid
                  AND ($7::text IS NULL OR status = $7)
                  AND (status NOT IN ('cancelled', 'completed') OR status = $3)
                RETURNING id, user_id, kind, name, prompt, cron_expr, session_policy, session_id,
                          status, next_run_at, last_run_at, token_ciphertext, token_nonce,
                          token_key_version, metadata, created_at, updated_at
                """,
                auth.user_id,
                timer_id,
                status.value,
                next_run_at,
                last_run_at,
                clear_token,
                expected_val,
            )
            if row is None:
                existing = await conn.fetchrow(
                    """
                    SELECT id, user_id, kind, name, prompt, cron_expr, session_policy, session_id,
                           status, next_run_at, last_run_at, token_ciphertext, token_nonce,
                           token_key_version, metadata, created_at, updated_at
                    FROM agent_timers
                    WHERE user_id = $1 AND id = $2::uuid
                    """,
                    auth.user_id,
                    timer_id,
                )
                if existing is None:
                    raise NotFoundError(f"timer not found: {timer_id}")
                return _row_to_timer(existing)
        return _row_to_timer(row)

    async def advance_after_fire(
        self, auth: AuthContext, timer_id: str, *, fired_at: datetime
    ) -> TimerSpec:
        t = await self.get(auth, timer_id)
        if t.status is not TimerStatus.ACTIVE:
            return t
        if t.kind is TimerKind.CRON and t.cron_expr:
            nxt = compute_next_cron_run(t.cron_expr, base=fired_at)
            return await self.update_status(
                auth,
                timer_id,
                TimerStatus.ACTIVE,
                next_run_at=nxt,
                last_run_at=fired_at,
                expected_status=TimerStatus.ACTIVE,
            )
        return await self.update_status(
            auth,
            timer_id,
            TimerStatus.COMPLETED,
            last_run_at=fired_at,
            expected_status=TimerStatus.ACTIVE,
        )

    async def refresh_user_tokens(
        self, auth: AuthContext, *, resume_reauth_paused: bool = True
    ) -> int:
        require_auth(auth)
        if not auth.sso_token or self._cipher is None:
            return 0
        updated = 0
        async with tenant_transaction(self._pool, auth) as conn:
            rows = await conn.fetch(
                """
                SELECT id, status FROM agent_timers
                WHERE user_id = $1 AND status IN ('active', 'paused_reauth_required')
                """,
                auth.user_id,
            )
            for r in rows:
                tid = str(r["id"])
                blob = self._cipher.encrypt(auth.sso_token, aad=build_timer_aad(auth.user_id, tid))
                new_status = (
                    TimerStatus.ACTIVE.value
                    if (
                        resume_reauth_paused
                        and r["status"] == TimerStatus.PAUSED_REAUTH_REQUIRED.value
                    )
                    else r["status"]
                )
                await conn.execute(
                    """
                    UPDATE agent_timers
                    SET token_ciphertext = $3, token_nonce = $4, token_key_version = $5,
                        status = $6, updated_at = now()
                    WHERE user_id = $1 AND id = $2::uuid
                    """,
                    auth.user_id,
                    tid,
                    blob.ciphertext,
                    blob.nonce,
                    blob.key_version,
                    new_status,
                )
                updated += 1
        return updated

    async def delete(self, auth: AuthContext, timer_id: str) -> bool:
        async with tenant_transaction(self._pool, auth) as conn:
            status = await conn.execute(
                "DELETE FROM agent_timers WHERE user_id = $1 AND id = $2::uuid",
                auth.user_id,
                timer_id,
            )
        try:
            return int(str(status).rsplit(" ", 1)[-1]) > 0
        except ValueError:
            return False


# =============================================================================================
# 3. Outbox (InMemory + PostgreSQL RLS)
# =============================================================================================


class InMemoryOutboxAdapter:
    """In-memory ``OutboxPort`` with idempotency key deduplication."""

    def __init__(self) -> None:
        self._items: dict[str, OutboxNotification] = {}
        self._idemp: dict[tuple[str, str], str] = {}
        self._lock = asyncio.Lock()

    async def enqueue(
        self, auth: AuthContext, notification: OutboxNotification
    ) -> tuple[OutboxNotification, bool]:
        require_auth(auth)
        if notification.user_id != auth.user_id:
            raise ValidationError("notification user_id must match auth.user_id")
        key = (auth.user_id, notification.idempotency_key)
        async with self._lock:
            existing_id = self._idemp.get(key)
            if existing_id is not None:
                return self._items[existing_id], False
            self._items[notification.id] = notification
            self._idemp[key] = notification.id
            return notification, True

    async def list_notifications(
        self, auth: AuthContext, *, unread_only: bool = False, limit: int = 50
    ) -> list[OutboxNotification]:
        require_auth(auth)
        rows = [
            n
            for n in self._items.values()
            if n.user_id == auth.user_id
            and (not unread_only or n.status in (OutboxStatus.PENDING, OutboxStatus.DEFERRED))
        ]
        rows.sort(key=lambda n: (n.created_at, n.id), reverse=True)
        return rows[:limit]

    async def mark_delivered(self, auth: AuthContext, notification_ids: Sequence[str]) -> int:
        require_auth(auth)
        now = utcnow()
        count = 0
        async with self._lock:
            for nid in notification_ids:
                n = self._items.get(nid)
                if n is not None and n.user_id == auth.user_id:
                    self._items[nid] = replace(n, status=OutboxStatus.DELIVERED, delivered_at=now)
                    count += 1
        return count


def _row_to_outbox(row: Mapping[str, Any]) -> OutboxNotification:
    return OutboxNotification(
        id=str(row["id"]),
        user_id=row["user_id"],
        session_id=str(row["session_id"]) if row["session_id"] is not None else None,
        timer_id=str(row["timer_id"]) if row["timer_id"] is not None else None,
        channel=row["channel"],
        priority=row["priority"],
        title=row["title"],
        body=row["body"],
        idempotency_key=row["idempotency_key"],
        status=OutboxStatus(row["status"]),
        quiet_until=row["quiet_until"],
        created_at=row["created_at"],
        delivered_at=row["delivered_at"],
    )


class PgOutboxAdapter:
    """PostgreSQL RLS ``OutboxPort``."""

    def __init__(self, pool: Any) -> None:
        self._pool = pool

    async def enqueue(
        self, auth: AuthContext, notification: OutboxNotification
    ) -> tuple[OutboxNotification, bool]:
        require_auth(auth)
        if notification.user_id != auth.user_id:
            raise ValidationError("notification user_id must match auth.user_id")
        async with tenant_transaction(self._pool, auth) as conn:
            await _assert_session_owned(conn, auth, notification.session_id)
            try:
                row = await conn.fetchrow(
                    """
                    INSERT INTO agent_outbox
                        (id, user_id, session_id, timer_id, channel, priority, title, body,
                         idempotency_key, status, quiet_until)
                    VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11)
                    ON CONFLICT (user_id, idempotency_key) DO NOTHING
                    RETURNING id, user_id, session_id, timer_id, channel, priority, title, body,
                              idempotency_key, status, quiet_until, created_at, delivered_at
                    """,
                    notification.id,
                    auth.user_id,
                    notification.session_id,
                    notification.timer_id,
                    notification.channel,
                    notification.priority,
                    notification.title,
                    notification.body,
                    notification.idempotency_key,
                    notification.status.value,
                    notification.quiet_until,
                )
            except Exception as exc:
                if _is_fk_violation(exc):
                    raise _fk_not_found(exc) from exc
                raise
            if row is not None:
                return _row_to_outbox(row), True
            existing = await conn.fetchrow(
                """
                SELECT id, user_id, session_id, timer_id, channel, priority, title, body,
                       idempotency_key, status, quiet_until, created_at, delivered_at
                FROM agent_outbox
                WHERE user_id = $1 AND idempotency_key = $2
                """,
                auth.user_id,
                notification.idempotency_key,
            )
        return _row_to_outbox(existing), False

    async def list_notifications(
        self, auth: AuthContext, *, unread_only: bool = False, limit: int = 50
    ) -> list[OutboxNotification]:
        async with tenant_transaction(self._pool, auth) as conn:
            if unread_only:
                rows = await conn.fetch(
                    """
                    SELECT id, user_id, session_id, timer_id, channel, priority, title, body,
                           idempotency_key, status, quiet_until, created_at, delivered_at
                    FROM agent_outbox
                    WHERE user_id = $1 AND status IN ('pending', 'deferred')
                    ORDER BY created_at DESC, id DESC
                    LIMIT $2
                    """,
                    auth.user_id,
                    limit,
                )
            else:
                rows = await conn.fetch(
                    """
                    SELECT id, user_id, session_id, timer_id, channel, priority, title, body,
                           idempotency_key, status, quiet_until, created_at, delivered_at
                    FROM agent_outbox
                    WHERE user_id = $1
                    ORDER BY created_at DESC, id DESC
                    LIMIT $2
                    """,
                    auth.user_id,
                    limit,
                )
        return [_row_to_outbox(r) for r in rows]

    async def mark_delivered(self, auth: AuthContext, notification_ids: Sequence[str]) -> int:
        if not notification_ids:
            return 0
        async with tenant_transaction(self._pool, auth) as conn:
            status = await conn.execute(
                """
                UPDATE agent_outbox
                SET status = 'delivered', delivered_at = now()
                WHERE user_id = $1 AND id = ANY($2::uuid[])
                """,
                auth.user_id,
                list(notification_ids),
            )
        try:
            return int(str(status).rsplit(" ", 1)[-1])
        except ValueError:
            return 0
