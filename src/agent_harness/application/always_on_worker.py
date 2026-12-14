"""Phase 2 Always-On Worker: Timer Scheduler + Event Inbox Consumer (spec §21.2).

Domain-agnostic orchestration of:
1. ``poll_due_timers``: polls ``TimerStorePort.claim_due()``, decrypts stored SSO tokens
   via ``TokenCipherPort`` (bound to ``AAD = user_id:timer_id``), enqueues deduplicated
   ``InboxEvent`` rows into ``EventInboxPort``, and advances/completes timers.
2. ``drain_inbox``: claims a single-active-worker batch for ``(user_id, session_id)``,
   merges batched prompts into one Run, opens a new session (for ``cron`` / ``new_session``)
   or reuses the originating session (for ``follow_up`` / ``reuse_session``), invokes the
   orchestrator with ``run_mode=RunMode.BACKGROUND``, and handles ``AuthenticationError``
   by pausing the timer as ``paused_reauth_required`` and appending a friendly re-login
   message directly inside that session.
"""

from __future__ import annotations

import contextlib
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime

from agent_harness.application.concurrency import RunConcurrencyGuard
from agent_harness.application.orchestrator import TurnOrchestrator, TurnOutcome, TurnResult
from agent_harness.domain.auth import AuthContext
from agent_harness.domain.common import new_id, utcnow
from agent_harness.domain.errors import AuthenticationError, RateLimitExceededError
from agent_harness.domain.runtime import (
    InboxEvent,
    RunMode,
    SessionPolicy,
    TimerSpec,
    TimerStatus,
    build_timer_aad,
)
from agent_harness.domain.session import NodeType, SessionNode, TurnStatus
from agent_harness.ports.governance import PermissionPort
from agent_harness.ports.runtime import EventInboxPort, TimerStorePort, TokenCipherPort
from agent_harness.ports.storage import SessionStorePort

logger = logging.getLogger(__name__)

__all__ = ["AlwaysOnWorker", "REAUTH_PROMPT_MESSAGE", "TickSummary"]

REAUTH_PROMPT_MESSAGE = (
    "您的登入憑證已過期，此排程任務已暫停。請重新登入後於此對話回覆「繼續」，"
    "系統將自動以最新憑證恢復執行。"
)

AuthVerifier = Callable[[TimerSpec, str], Awaitable[AuthContext]]

#: inbox events are ``done`` only when the run actually succeeded
_SUCCESS_OUTCOMES = frozenset({TurnOutcome.COMPLETED, TurnOutcome.SILENT_COMPLETE})


def _needs_reauth(result: TurnResult | None) -> bool:
    """A run that failed inside the loop on expired credentials (LLM gateway / MCP / A2A).

    ``TurnOrchestrator`` converts in-loop exceptions into ``TurnResult(FAILED)``, so the
    failure kind arrives as ``error_type`` rather than as a raised exception.
    """
    return (
        result is not None
        and result.outcome is TurnOutcome.FAILED
        and result.error_type == AuthenticationError.__name__
    )


@dataclass(frozen=True, slots=True)
class TickSummary:
    due_timers: int
    enqueued_events: int
    executed_runs: int
    reauth_paused: int
    errors: int


class AlwaysOnWorker:
    """Stateless worker driving Phase 2 Always-On timers and Event Inbox batches."""

    def __init__(
        self,
        *,
        inbox: EventInboxPort,
        timers: TimerStorePort,
        sessions: SessionStorePort,
        orchestrator: TurnOrchestrator,
        cipher: TokenCipherPort | None = None,
        permissions: PermissionPort | None = None,
        auth_verifier: AuthVerifier | None = None,
        concurrency: RunConcurrencyGuard | None = None,
    ) -> None:
        self._inbox = inbox
        self._timers = timers
        self._sessions = sessions
        self._orchestrator = orchestrator
        self._cipher = cipher
        self._permissions = permissions
        self._auth_verifier = auth_verifier
        self._concurrency = concurrency

    async def _build_timer_auth(self, timer: TimerSpec) -> AuthContext:
        token = ""
        if timer.encrypted_token is not None and self._cipher is not None:
            aad = build_timer_aad(timer.user_id, timer.id)
            token = self._cipher.decrypt(timer.encrypted_token, aad=aad)
        if self._auth_verifier is not None:
            auth = await self._auth_verifier(timer, token)
        else:
            auth = AuthContext(user_id=timer.user_id, sso_token=token)
        if self._permissions is not None:
            caps = await self._permissions.resolve_capabilities(auth)
            auth = auth.with_capabilities(caps)
        return auth

    async def _resolve_session_id(self, auth: AuthContext, timer: TimerSpec, now: datetime) -> str:
        policy = timer.effective_session_policy
        if policy is SessionPolicy.REUSE_SESSION and timer.session_id:
            try:
                await self._sessions.get_session(auth, timer.session_id)
                return timer.session_id
            except Exception:
                pass
        date_tag = now.strftime("%Y-%m-%d %H:%M")
        title = f"[排程] {timer.name} ({date_tag})"
        session = await self._sessions.create_session(auth, title=title)
        return session.id

    async def tick(
        self,
        *,
        now: datetime | None = None,
        limit: int = 50,
        user_id: str | None = None,
    ) -> TickSummary:
        """Poll due timers, enqueue into Event Inbox, and drain each triggered session.

        When ``user_id`` is provided, only timers belonging to that tenant are claimed and run.
        """
        ref = now or utcnow()
        if user_id is not None:
            due = await self._timers.claim_due(now=ref, limit=limit, user_id=user_id)
            due = [t for t in due if t.user_id == user_id]
        else:
            due = await self._timers.claim_due(now=ref, limit=limit)
        enqueued = 0
        executed = 0
        reauth_paused = 0
        errors = 0

        for timer in due:
            # isolate every timer: one failing timer (deleted session, store error, ...)
            # must never block the other tenants' timers behind it
            try:
                outcome = await self._process_timer(timer, ref)
            except Exception:
                logger.exception("failed to process timer %s", timer.id)
                errors += 1
                continue
            enqueued += outcome.enqueued_events
            executed += outcome.executed_runs
            reauth_paused += outcome.reauth_paused
            errors += outcome.errors

        return TickSummary(
            due_timers=len(due),
            enqueued_events=enqueued,
            executed_runs=executed,
            reauth_paused=reauth_paused,
            errors=errors,
        )

    async def _process_timer(self, timer: TimerSpec, ref: datetime) -> TickSummary:
        """Fire one due timer; the returned counts exclude ``due_timers`` (always 0)."""
        base_auth = AuthContext(user_id=timer.user_id)
        try:
            auth = await self._build_timer_auth(timer)
        except AuthenticationError:
            await self._handle_reauth_required(base_auth, timer, ref)
            return TickSummary(0, 0, 0, 1, 0)
        except Exception:
            logger.exception("failed to build auth for timer %s", timer.id)
            return TickSummary(0, 0, 0, 0, 1)

        session_id = await self._resolve_session_id(auth, timer, ref)
        ext_id = f"timer:{timer.id}:{timer.next_run_at.isoformat()}"
        ev = InboxEvent(
            id=new_id(),
            user_id=auth.user_id,
            session_id=session_id,
            source=timer.kind.value,
            external_event_id=ext_id,
            run_mode=RunMode.BACKGROUND,
            timer_id=timer.id,
            payload={"prompt": timer.prompt, "timer_name": timer.name},
        )
        _, inserted = await self._inbox.enqueue(auth, ev)
        enqueued = 1 if inserted else 0

        try:
            result, deferred = await self._drain_session_inbox_status(auth, session_id)
        except AuthenticationError:
            await self._handle_reauth_required(base_auth, timer, ref, session_id=session_id)
            return TickSummary(0, enqueued, 0, 1, 0)
        except Exception:
            logger.exception("background run failed for timer %s", timer.id)
            await self._timers.advance_after_fire(auth, timer.id, fired_at=ref)
            return TickSummary(0, enqueued, 0, 0, 1)
        if deferred:
            # Background pool saturated: do not advance/complete the timer yet so a one-shot
            # timer is not marked completed before its pending inbox event actually runs.
            return TickSummary(0, enqueued, 0, 0, 0)
        if _needs_reauth(result):
            await self._handle_reauth_required(base_auth, timer, ref, session_id=session_id)
            return TickSummary(0, enqueued, 1, 1, 0)
        # Advance cron / complete one-shot only after the run is not blocked on re-auth
        # (claim_due's lease prevents concurrent ticks from re-firing while running)
        await self._timers.advance_after_fire(auth, timer.id, fired_at=ref)
        return TickSummary(0, enqueued, 1 if result is not None else 0, 0, 0)

    async def _handle_reauth_required(
        self,
        auth: AuthContext,
        timer: TimerSpec,
        now: datetime,
        *,
        session_id: str | None = None,
    ) -> None:
        updated = await self._timers.update_status(
            auth,
            timer.id,
            TimerStatus.PAUSED_REAUTH_REQUIRED,
            next_run_at=timer.next_run_at,
            expected_status=TimerStatus.ACTIVE,
        )
        if updated.status is not TimerStatus.PAUSED_REAUTH_REQUIRED:
            return
        sid = session_id or await self._resolve_session_id(auth, timer, now)
        session = await self._sessions.get_session(auth, sid)
        if session.status is not TurnStatus.IDLE:
            # an active turn (RUNNING / WAITING_HITL) owns the leaf: appending here would
            # split its tool-call / tool-result pairing; the paused timer is the record
            logger.info(
                "timer %s paused for re-auth; session %s busy (%s), notice not appended",
                timer.id,
                sid,
                session.status,
            )
            return
        # ``branch_id`` is server-assigned by the SessionStorePort (never caller-supplied)
        await self._sessions.append_node(
            auth,
            SessionNode(
                id=new_id(),
                session_id=sid,
                parent_id=session.active_leaf_id,
                node_type=NodeType.ASSISTANT,
                payload={
                    "text": REAUTH_PROMPT_MESSAGE,
                    "turn_id": new_id(),
                    "timer_id": timer.id,
                    "reauth_required": True,
                },
            ),
        )

    async def drain_session_inbox(self, auth: AuthContext, session_id: str) -> TurnResult | None:
        """Claim all pending inbox events for ``(auth.user_id, session_id)`` as ONE batched Run.

        With a :class:`RunConcurrencyGuard`, a background slot is acquired *before* the
        batch is claimed: when background capacity is saturated the events stay
        ``pending`` (never ``failed``) and ``None`` is returned so a later drain runs them.
        """
        result, _deferred = await self._drain_session_inbox_status(auth, session_id)
        return result

    async def _drain_session_inbox_status(
        self, auth: AuthContext, session_id: str
    ) -> tuple[TurnResult | None, bool]:
        if self._concurrency is None:
            return await self._drain_claimed(auth, session_id), False
        try:
            permit = await self._concurrency.acquire_background(auth.user_id)
        except RateLimitExceededError:
            logger.info(
                "background capacity saturated; inbox for session %s left pending", session_id
            )
            return None, True
        try:
            return await self._drain_claimed(auth, session_id), False
        finally:
            permit.release()

    async def _drain_claimed(self, auth: AuthContext, session_id: str) -> TurnResult | None:
        batch = await self._inbox.claim_batch(auth, session_id=session_id)
        if not batch:
            return None
        event_ids = [e.id for e in batch]
        prompts = [
            str(e.payload.get("prompt") or e.payload.get("content") or "").strip() for e in batch
        ]
        merged = "\n\n".join(p for p in prompts if p)
        if not merged:
            await self._inbox.mark_done(auth, event_ids)
            return None
        primary = batch[0]
        try:
            result = await self._orchestrator.run_turn(
                auth,
                session_id,
                merged,
                run_mode=primary.run_mode,
                trigger_source=primary.source,
                timer_id=primary.timer_id,
            )
        except BaseException as exc:
            # BaseException too: a cancelled run (pod shutdown) must not leave the
            # claimed batch in ``processing`` forever (it would block the session inbox)
            with contextlib.suppress(Exception):
                await self._inbox.mark_failed(auth, event_ids, str(exc) or type(exc).__name__)
            raise
        if result.outcome in _SUCCESS_OUTCOMES:
            await self._inbox.mark_done(auth, event_ids)
        else:
            reason = result.error or f"run ended with outcome {result.outcome.value}"
            await self._inbox.mark_failed(auth, event_ids, reason)
        return result
