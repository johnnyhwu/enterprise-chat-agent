"""TurnService: the ``RunTurnUseCase`` behind inbound adapters (spec §5.4).

Turns run as background coroutines on the Main Agent pod and are never bound to the
HTTP connection that started them: an inbound adapter calls :meth:`start_turn`, gets a
``turn_id`` back immediately and the UI follows progress through the session's
``RealtimeBusPort`` stream (``Last-Event-ID`` replay).

Pre-flight checks (ownership, idle session, parent node, HITL state) run synchronously
so callers get a precise error instead of a silently failed background task; the
orchestrator's optimistic session lock still guards the remaining race window.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections import OrderedDict
from dataclasses import dataclass

from agent_harness.application.concurrency import RunConcurrencyGuard, RunPermit
from agent_harness.application.orchestrator import (
    HitlDecision,
    TurnOrchestrator,
    TurnOutcome,
    TurnResult,
    validate_client_options,
)
from agent_harness.application.queue_manager import PendingQueueManager
from agent_harness.domain.auth import AuthContext
from agent_harness.domain.common import is_uuid, new_id
from agent_harness.domain.errors import (
    ConcurrencyConflictError,
    HarnessError,
    InvalidStateTransitionError,
    NotFoundError,
    SessionNotFoundError,
    ValidationError,
)
from agent_harness.domain.events import StreamEvent, StreamEventType
from agent_harness.domain.session import TurnStatus
from agent_harness.ports.inbound import RunTurnCommand, TurnAccepted
from agent_harness.ports.realtime import RealtimeBusPort
from agent_harness.ports.storage import SessionStorePort

logger = logging.getLogger(__name__)

MAX_CONTENT_CHARS = 100_000
MAX_ATTACHMENTS = 20


@dataclass(slots=True)
class _Tracked:
    user_id: str
    session_id: str
    task: asyncio.Task[TurnResult]


class TurnService:
    """Starts, resumes and answers turns in the background; tracks results per tenant."""

    def __init__(
        self,
        orchestrator: TurnOrchestrator,
        sessions: SessionStorePort,
        queue: PendingQueueManager,
        bus: RealtimeBusPort | None = None,
        *,
        auto_create_sessions: bool = False,
        max_tracked_results: int = 1_000,
        concurrency: RunConcurrencyGuard | None = None,
    ) -> None:
        self._orch = orchestrator
        self._sessions = sessions
        self._queue = queue
        self._bus = bus
        self._auto_create = auto_create_sessions
        self._max_tracked = max_tracked_results
        self._tracked: OrderedDict[str, _Tracked] = OrderedDict()
        self._concurrency = concurrency

    @property
    def orchestrator(self) -> TurnOrchestrator:
        return self._orch

    # ------------------------------------------------------------------ use cases
    async def start_turn(
        self, auth: AuthContext, command: RunTurnCommand, *, turn_id: str | None = None
    ) -> TurnAccepted:
        content = command.content
        if not isinstance(content, str) or not content.strip():
            raise ValidationError("user_message must be non-empty")
        if len(content) > MAX_CONTENT_CHARS:
            raise ValidationError("user_message is too long")
        if len(command.attachment_ids) > MAX_ATTACHMENTS:
            raise ValidationError(f"at most {MAX_ATTACHMENTS} attachments per turn")
        client_options = validate_client_options(command.client_options)
        session = await self._owned_or_created(auth, command.session_id)
        if session.status is not TurnStatus.IDLE:
            raise ConcurrencyConflictError("session already has an active turn")
        if command.fork_from_root and command.parent_node_id is not None:
            raise ValidationError("fork_from_root and parent_node_id are mutually exclusive")
        if command.parent_node_id is not None:
            await self._sessions.get_node(auth, command.session_id, command.parent_node_id)
        tid = turn_id or new_id()
        permit = self._admit(auth)
        self._launch(
            auth,
            command.session_id,
            tid,
            self._orch.run_turn(
                auth,
                command.session_id,
                content,
                attachment_ids=tuple(command.attachment_ids),
                parent_node_id=command.parent_node_id,
                turn_id=tid,
                client_options=client_options,
                fork_from_root=command.fork_from_root,
            ),
            permit=permit,
        )
        return TurnAccepted(command.session_id, tid)

    async def resume_turn(self, auth: AuthContext, session_id: str) -> TurnAccepted | None:
        await self._sessions.get_session(auth, session_id)
        latest = await self._sessions.get_latest_checkpoint(auth, session_id)
        if latest is None or not latest.needs_recovery or latest.extra.get("awaiting_hitl"):
            return None
        if self.is_running(latest.turn_id):
            raise ConcurrencyConflictError("this turn is still running on this worker")
        permit = self._admit(auth)
        self._launch(
            auth, session_id, latest.turn_id, self._resume(auth, session_id), permit=permit
        )
        return TurnAccepted(session_id, latest.turn_id)

    async def submit_hitl_response(
        self,
        auth: AuthContext,
        session_id: str,
        turn_id: str,
        choice: str,
        decision: str | None = None,
    ) -> TurnAccepted:
        """Answer a waiting turn; an explicit ``decision`` (approve / reject / cancel)
        overrides any interpretation of the free-text ``choice``."""
        if not isinstance(choice, str):
            raise ValidationError("answer must be a string")
        if decision is None and not choice.strip():
            raise ValidationError("answer must be non-empty")
        if decision is not None:
            try:
                decision = HitlDecision(decision).value
            except ValueError as exc:
                raise ValidationError(f"unknown HITL decision {decision!r}") from exc
        session = await self._sessions.get_session(auth, session_id)
        if session.status is not TurnStatus.WAITING_HITL or session.active_turn_id != turn_id:
            raise InvalidStateTransitionError("this turn is not waiting for user input")
        permit = self._admit(auth)
        self._launch(
            auth,
            session_id,
            turn_id,
            self._orch.submit_hitl_response(auth, session_id, turn_id, choice, decision=decision),
            permit=permit,
        )
        return TurnAccepted(session_id, turn_id)

    async def cancel_turn(self, auth: AuthContext, session_id: str) -> None:
        """Cancel the active turn: a running one via the control channel; a turn parked
        in ``WAITING_HITL`` has no live loop to signal, so it is resumed with an explicit
        ``cancel`` decision and closes out cleanly as cancelled."""
        session = await self._sessions.get_session(auth, session_id)
        await self._queue.cancel_turn(auth, session_id, session.active_turn_id)
        turn_id = session.active_turn_id
        if (
            session.status is TurnStatus.WAITING_HITL
            and turn_id is not None
            and not self.is_running(turn_id)
        ):
            self._launch(
                auth,
                session_id,
                turn_id,
                self._orch.submit_hitl_response(
                    auth, session_id, turn_id, "", decision=HitlDecision.CANCEL
                ),
            )

    # ------------------------------------------------------------------ results
    def is_running(self, turn_id: str) -> bool:
        tracked = self._tracked.get(turn_id)
        return tracked is not None and not tracked.task.done()

    async def wait(
        self, auth: AuthContext, turn_id: str, *, timeout_seconds: float | None = None
    ) -> TurnResult:
        """Await a turn launched by *this* worker. Foreign turns look like unknown ones."""
        tracked = self._tracked.get(turn_id)
        if tracked is None or tracked.user_id != auth.user_id:
            raise NotFoundError(turn_id)
        async with asyncio.timeout(timeout_seconds):
            return await asyncio.shield(tracked.task)

    async def run_and_wait(
        self, auth: AuthContext, command: RunTurnCommand, *, timeout_seconds: float | None = None
    ) -> TurnResult:
        accepted = await self.start_turn(auth, command)
        return await self.wait(auth, accepted.turn_id, timeout_seconds=timeout_seconds)

    async def shutdown(self) -> None:
        """Cancel in-flight turns (their checkpoints let another pod resume them)."""
        tasks = [t.task for t in self._tracked.values() if not t.task.done()]
        for task in tasks:
            task.cancel()
        for task in tasks:
            with contextlib.suppress(BaseException):
                await task
        await self._orch.drain_background()

    # ------------------------------------------------------------------ internals
    async def _owned_or_created(self, auth: AuthContext, session_id: str):
        try:
            return await self._sessions.get_session(auth, session_id)
        except SessionNotFoundError:
            if not self._auto_create or not is_uuid(session_id):
                raise
        try:
            return await self._sessions.create_session(auth, session_id=session_id)
        except ConcurrencyConflictError:
            # the id exists for *another* tenant: indistinguishable from "not found"
            raise SessionNotFoundError(session_id) from None

    async def _resume(self, auth: AuthContext, session_id: str) -> TurnResult:
        result = await self._orch.resume_turn(auth, session_id)
        if result is None:
            raise InvalidStateTransitionError("there is no interrupted turn to resume")
        return result

    def _admit(self, auth: AuthContext) -> RunPermit | None:
        """Interactive admission control; raises ``RateLimitExceededError`` when saturated.

        Called after every pre-flight check (so a rejected request never consumes a slot)
        and before the run coroutine is created.
        """
        if self._concurrency is None:
            return None
        return self._concurrency.try_acquire_interactive(auth.user_id)

    def _launch(
        self,
        auth: AuthContext,
        session_id: str,
        turn_id: str,
        coro,
        *,
        permit: RunPermit | None = None,
    ) -> None:
        try:
            task = asyncio.ensure_future(self._guard(auth, session_id, turn_id, coro, permit))
        except BaseException:
            coro.close()
            if permit is not None:
                permit.release()
            raise

        def _on_done(_task: asyncio.Task[TurnResult]) -> None:
            # a task cancelled before its first step never ran ``_guard``'s ``finally``:
            # release its slot here and close the never-started run coroutine
            coro.close()
            if permit is not None:
                permit.release()

        task.add_done_callback(_on_done)
        task.add_done_callback(_retrieve)
        self._tracked[turn_id] = _Tracked(auth.user_id, session_id, task)
        self._tracked.move_to_end(turn_id)
        self._evict()

    async def _guard(
        self,
        auth: AuthContext,
        session_id: str,
        turn_id: str,
        coro,
        permit: RunPermit | None = None,
    ) -> TurnResult:
        try:
            return await coro
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("background turn %s failed before streaming: %r", turn_id, exc)
            await self._emit_failure(auth, session_id, turn_id, exc)
            raise
        finally:
            # a run parked in WAITING_HITL returns here too: the answer re-admits it
            if permit is not None:
                permit.release()

    async def _emit_failure(
        self, auth: AuthContext, session_id: str, turn_id: str, exc: Exception
    ) -> None:
        if self._bus is None:
            return
        message = (
            str(exc) or type(exc).__name__
            if isinstance(exc, HarnessError)
            else f"internal error ({type(exc).__name__})"
        )
        with contextlib.suppress(Exception):
            await self._bus.append_stream_event(
                auth,
                StreamEvent(
                    StreamEventType.ERROR,
                    session_id,
                    turn_id,
                    {"error": type(exc).__name__, "message": message},
                ),
            )
            await self._bus.append_stream_event(
                auth,
                StreamEvent(
                    StreamEventType.DONE,
                    session_id,
                    turn_id,
                    {"outcome": TurnOutcome.FAILED.value},
                ),
            )

    def _evict(self) -> None:
        excess = len(self._tracked) - self._max_tracked
        if excess <= 0:
            return
        finished = [tid for tid, t in self._tracked.items() if t.task.done()]  # oldest first
        for tid in finished[:excess]:  # never forget a running turn
            self._tracked.pop(tid)


def _retrieve(task: asyncio.Task[TurnResult]) -> None:
    """Mark a background failure as retrieved (it is logged and streamed already)."""
    if not task.cancelled():
        task.exception()
