"""Turn dispatch: where a turn accepted by the BFF actually runs (spec §2.1, §5.4).

* :class:`HttpMainAgentDispatcher` — production. Forwards the turn to the stateless
  Main Agent Service (``POST {MAIN_AGENT_URL}/internal/v1/turns/run``) with the
  caller's own SSO token; the Main Agent runs it in a background coroutine and
  streams into the shared ``RealtimeBusPort``.
* :class:`InProcessMainAgentDispatcher` — zero-config local demo / E2E. Runs a
  ``TurnOrchestrator`` in background ``asyncio.Task``s sharing the BFF's stores and
  bus, so ``uvicorn backend_bff.app:app`` is a complete product.

Execution is decoupled from the HTTP request: endpoints return ``202`` immediately
and the browser follows progress over SSE.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol, runtime_checkable

import httpx

from agent_harness.application.orchestrator import TurnOrchestrator, TurnResult
from agent_harness.application.queue_manager import PendingQueueManager
from agent_harness.domain.auth import AuthContext
from agent_harness.domain.common import new_id
from agent_harness.domain.errors import (
    ConcurrencyConflictError,
    HarnessError,
    InvalidStateTransitionError,
    SessionNotFoundError,
    ValidationError,
)
from agent_harness.domain.events import StreamEvent, StreamEventType
from agent_harness.domain.pending_queue import PendingInput
from agent_harness.domain.session import TurnStatus
from agent_harness.ports.realtime import RealtimeBusPort
from agent_harness.ports.storage import SessionStorePort

logger = logging.getLogger(__name__)

RUN_TURN_PATH = "/internal/v1/turns/run"
HITL_PATH = "/internal/v1/turns/hitl"
MAX_DRAIN_ROUNDS = 5

#: explicit HITL choice forwarded end-to-end (``HitlDecision`` values)
HitlDecisionValue = Literal["approve", "reject", "cancel"]


class DispatchError(HarnessError):
    """The Main Agent could not accept the turn (network / 5xx)."""


@dataclass(frozen=True, slots=True)
class TurnRequest:
    """Note: no ``user_id`` — identity travels only as the verified ``AuthContext``."""

    session_id: str
    content: str
    turn_id: str = field(default_factory=new_id)
    parent_node_id: str | None = None
    #: edit of the session's first message: new root node on a fresh branch
    fork_from_root: bool = False
    attachment_ids: tuple[str, ...] = ()
    #: opaque UI options for the Main Agent's TurnPlanner (spec §18); validated by the BFF
    client_options: Mapping[str, Any] = field(default_factory=dict)

    def to_main_agent_json(self) -> dict[str, Any]:
        """Body of ``POST /internal/v1/turns/run`` (the Main Agent assigns the turn id)."""
        body: dict[str, Any] = {
            "session_id": self.session_id,
            "user_message": self.content,
            "parent_node_id": self.parent_node_id,
            "attachment_ids": list(self.attachment_ids),
        }
        if self.fork_from_root:  # omitted when false: older Main Agents forbid unknown keys
            body["fork_from_root"] = True
        if self.client_options:  # omitted when empty: older Main Agents forbid unknown keys
            body["client_options"] = dict(self.client_options)
        return body


@runtime_checkable
class TurnDispatcher(Protocol):
    mode: str

    async def dispatch_turn(self, auth: AuthContext, request: TurnRequest) -> str:
        """Start the turn asynchronously and return its ``turn_id``."""
        ...

    async def dispatch_hitl(
        self,
        auth: AuthContext,
        session_id: str,
        turn_id: str,
        answer: str,
        *,
        decision: HitlDecisionValue | None = None,
    ) -> None:
        """Answer a waiting turn; ``decision`` is authoritative over ``answer`` when set."""
        ...

    def is_busy(self, session_id: str) -> bool:
        """True while this process still owns background work for the session."""
        ...

    def active_turns(self, user_id: str) -> int: ...

    async def aclose(self) -> None: ...


def merge_pending(items: Sequence[PendingInput]) -> tuple[str, tuple[str, ...]]:
    content = "\n\n".join(i.content for i in items)
    attachments: list[str] = []
    for item in items:
        attachments.extend(a for a in item.attachment_ids if a not in attachments)
    return content, tuple(attachments)


async def take_leftover_pending(
    queue: PendingQueueManager, auth: AuthContext, session_id: str, turn_id: str
) -> list[PendingInput]:
    """Atomically consume every still-queued item (iteration + after_turn modes)."""
    items = await queue.take_for_iteration(auth, session_id, turn_id)
    items += await queue.take_after_turn(auth, session_id, turn_id)
    items.sort(key=lambda p: (p.created_at is None, p.created_at, p.id))
    return items


# =============================================================================== HTTP


class HttpMainAgentDispatcher:
    """Forward turns to the Main Agent Service, authenticating as the end user."""

    mode = "http"

    def __init__(
        self,
        base_url: str,
        *,
        client: httpx.AsyncClient | None = None,
        timeout_seconds: float = 10.0,
    ) -> None:
        if not base_url:
            raise ValueError("MAIN_AGENT_URL is required for the http dispatcher")
        self._base = base_url.rstrip("/")
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(timeout=timeout_seconds)

    async def _post(self, auth: AuthContext, path: str, body: dict[str, Any]) -> httpx.Response:
        headers = {"Authorization": f"Bearer {auth.sso_token}"}
        if auth.request_id:
            headers["X-Request-ID"] = auth.request_id
        try:
            response = await self._client.post(f"{self._base}{path}", json=body, headers=headers)
        except httpx.HTTPError as exc:
            raise DispatchError(f"main agent unreachable: {type(exc).__name__}") from exc
        if response.status_code == 404:
            raise SessionNotFoundError(str(body.get("session_id")))
        if response.status_code == 409:
            raise ConcurrencyConflictError(
                _detail(response) or "session already has an active turn"
            )
        if response.status_code in (400, 422):
            raise ValidationError(_detail(response) or "main agent rejected the request")
        if response.status_code >= 400:
            raise DispatchError(f"main agent returned HTTP {response.status_code}")
        return response

    async def dispatch_turn(self, auth: AuthContext, request: TurnRequest) -> str:
        response = await self._post(auth, RUN_TURN_PATH, request.to_main_agent_json())
        with contextlib.suppress(ValueError):
            data = response.json()
            if isinstance(data, dict) and isinstance(data.get("turn_id"), str):
                return data["turn_id"]
        return request.turn_id

    async def dispatch_hitl(
        self,
        auth: AuthContext,
        session_id: str,
        turn_id: str,
        answer: str,
        *,
        decision: HitlDecisionValue | None = None,
    ) -> None:
        body: dict[str, Any] = {"session_id": session_id, "turn_id": turn_id, "answer": answer}
        if decision is not None:  # omitted when unset: older Main Agents forbid unknown keys
            body["decision"] = decision
        await self._post(auth, HITL_PATH, body)

    def is_busy(self, session_id: str) -> bool:
        return False  # the Main Agent pods own execution state

    def active_turns(self, user_id: str) -> int:
        return 0

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()


def _detail(response: httpx.Response) -> str | None:
    with contextlib.suppress(ValueError):
        data = response.json()
        if isinstance(data, dict) and isinstance(data.get("detail"), str):
            return data["detail"]
    return None


# =============================================================================== in-process


@dataclass(slots=True)
class _Job:
    user_id: str
    task: asyncio.Task[Any]


class InProcessMainAgentDispatcher:
    """Run turns on a local ``TurnOrchestrator`` in tracked background tasks."""

    mode = "inprocess"

    def __init__(
        self,
        orchestrator: TurnOrchestrator,
        *,
        sessions: SessionStorePort,
        queue: PendingQueueManager,
        bus: RealtimeBusPort,
    ) -> None:
        self._orchestrator = orchestrator
        self._sessions = sessions
        self._queue = queue
        self._bus = bus
        self._jobs: dict[str, _Job] = {}
        self._closed = False
        self.results: list[TurnResult] = []  # most recent results (diagnostics / tests)

    # -- TurnDispatcher ------------------------------------------------------------------
    async def dispatch_turn(self, auth: AuthContext, request: TurnRequest) -> str:
        self._start(auth, request.session_id, self._run_turn(auth, request), request.turn_id)
        return request.turn_id

    async def dispatch_hitl(
        self,
        auth: AuthContext,
        session_id: str,
        turn_id: str,
        answer: str,
        *,
        decision: HitlDecisionValue | None = None,
    ) -> None:
        self._start(
            auth,
            session_id,
            self._run_hitl(auth, session_id, turn_id, answer, decision),
            turn_id,
        )

    def is_busy(self, session_id: str) -> bool:
        job = self._jobs.get(session_id)
        return job is not None and not job.task.done()

    def active_turns(self, user_id: str) -> int:
        return sum(1 for j in self._jobs.values() if j.user_id == user_id and not j.task.done())

    async def wait_idle(self, session_id: str | None = None, wait_seconds: float = 10.0) -> None:
        """Await background work (tests / graceful shutdown)."""
        jobs = [
            j.task for sid, j in list(self._jobs.items()) if session_id is None or sid == session_id
        ]
        if jobs:
            await asyncio.wait_for(asyncio.gather(*jobs, return_exceptions=True), wait_seconds)

    async def aclose(self) -> None:
        self._closed = True
        tasks = [j.task for j in self._jobs.values() if not j.task.done()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._jobs.clear()
        with contextlib.suppress(Exception):
            await asyncio.wait_for(self._orchestrator.drain_background(), 5)

    # -- internals -----------------------------------------------------------------------
    def _start(self, auth: AuthContext, session_id: str, coro: Any, turn_id: str) -> None:
        if self._closed:
            coro.close()
            raise DispatchError("dispatcher is shutting down")
        if self.is_busy(session_id):
            coro.close()
            raise ConcurrencyConflictError("session already has an active turn")
        task = asyncio.create_task(coro, name=f"turn:{session_id}:{turn_id}")
        self._jobs[session_id] = _Job(auth.user_id, task)

        def _done(t: asyncio.Task[Any]) -> None:
            job = self._jobs.get(session_id)
            if job is not None and job.task is t:
                del self._jobs[session_id]
            if not t.cancelled() and t.exception() is not None:
                logger.error("background turn task failed: %r", t.exception())

        task.add_done_callback(_done)

    async def _run_turn(self, auth: AuthContext, request: TurnRequest) -> None:
        await self._guarded(
            auth,
            request.session_id,
            request.turn_id,
            self._orchestrator.run_turn(
                auth,
                request.session_id,
                request.content,
                attachment_ids=request.attachment_ids,
                parent_node_id=request.parent_node_id,
                turn_id=request.turn_id,
                client_options=request.client_options,
                fork_from_root=request.fork_from_root,
            ),
        )
        await self._drain_leftovers(auth, request.session_id)

    async def _run_hitl(
        self,
        auth: AuthContext,
        session_id: str,
        turn_id: str,
        answer: str,
        decision: HitlDecisionValue | None = None,
    ) -> None:
        await self._guarded(
            auth,
            session_id,
            turn_id,
            self._orchestrator.submit_hitl_response(
                auth, session_id, turn_id, answer, decision=decision
            ),
        )
        await self._drain_leftovers(auth, session_id)

    async def _guarded(self, auth: AuthContext, session_id: str, turn_id: str, coro: Any) -> bool:
        try:
            result = await coro
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # setup failures never reach the orchestrator's own events
            logger.warning("turn %s failed before streaming: %s", turn_id, exc)
            await self._emit_error(auth, session_id, turn_id, exc)
            return False
        self.results.append(result)
        del self.results[:-50]
        return True

    async def _drain_leftovers(self, auth: AuthContext, session_id: str) -> None:
        """Queue items that arrived after the last iteration boundary start a new turn."""
        for _ in range(MAX_DRAIN_ROUNDS):
            try:
                session = await self._sessions.get_session(auth, session_id)
                if session.status is not TurnStatus.IDLE:
                    return
                turn_id = new_id()
                items = await take_leftover_pending(self._queue, auth, session_id, turn_id)
            except HarnessError:
                logger.exception("could not drain pending queue for %s", session_id)
                return
            if not items:
                return
            content, attachments = merge_pending(items)
            ok = await self._guarded(
                auth,
                session_id,
                turn_id,
                self._orchestrator.run_turn(
                    auth, session_id, content, attachment_ids=attachments, turn_id=turn_id
                ),
            )
            if not ok:
                return

    async def _emit_error(
        self, auth: AuthContext, session_id: str, turn_id: str, exc: Exception
    ) -> None:
        message = str(exc) if isinstance(exc, HarnessError) else "internal error"
        if isinstance(exc, ConcurrencyConflictError | InvalidStateTransitionError):
            message = message or "session already has an active turn"
        with contextlib.suppress(Exception):
            await self._bus.append_stream_event(
                auth,
                StreamEvent(
                    event_type=StreamEventType.ERROR,
                    session_id=session_id,
                    turn_id=turn_id,
                    payload={"error": type(exc).__name__, "message": message[:500]},
                ),
            )
