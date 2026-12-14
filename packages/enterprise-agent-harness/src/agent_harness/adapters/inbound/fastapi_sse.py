"""FastAPI inbound adapter for the Main Agent internal API (spec §2.1 #2, §5.4, §10.3).

The Backend BFF calls these endpoints on behalf of an authenticated user, forwarding the
user's SSO token as ``Authorization: Bearer``. Every request is authenticated here
(``Authenticator`` -> verified ``AuthContext`` + AAA capabilities); request bodies are
strict (``extra="forbid"``) so an identity field such as ``user_id`` is rejected outright.

Endpoints
---------
``GET  /health``                     liveness probe
``POST /internal/v1/turns/run``      start a turn   -> 202 ``{session_id, turn_id}``
``POST /internal/v1/turns/resume``   resume an interrupted turn from its checkpoint
``POST /internal/v1/turns/hitl``     answer an ``ask_user`` prompt and resume the turn
``POST /internal/v1/turns/cancel``   cancel the session's running turn

Turns run in the background (decoupled from this connection). Each mutating endpoint
accepts two optional response modes: ``"wait": true`` returns the final ``TurnResult``
and ``"stream": true`` (or ``Accept: text/event-stream``) streams this turn's events as
SSE until ``done`` / ``error`` / ``hitl_prompt``.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager
from typing import Any, Literal

from fastapi import Depends, FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from agent_harness.adapters.inbound.auth import Authenticator
from agent_harness.adapters.outbound._common import AdapterUnavailableError, PermissionDeniedError
from agent_harness.application.orchestrator import TurnResult, validate_client_options
from agent_harness.application.turn_service import TurnService
from agent_harness.domain.auth import AuthContext
from agent_harness.domain.common import new_id
from agent_harness.domain.errors import (
    AuthenticationError,
    ConcurrencyConflictError,
    HarnessError,
    InvalidStateTransitionError,
    NotFoundError,
    RateLimitExceededError,
    ValidationError,
)
from agent_harness.domain.events import StreamEvent, StreamEventType
from agent_harness.ports.inbound import RunTurnCommand, TurnAccepted
from agent_harness.ports.realtime import RealtimeBusPort

__all__ = [
    "CancelTurnRequest",
    "HitlAnswerRequest",
    "ResumeTurnRequest",
    "RunTurnRequest",
    "create_main_agent_app",
    "format_sse",
]

logger = logging.getLogger(__name__)

TERMINAL_EVENTS = frozenset(
    {StreamEventType.DONE, StreamEventType.ERROR, StreamEventType.HITL_PROMPT}
)
_ID_FIELD = Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_\-]+$")
_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9._\-]{1,128}\Z")


def _sanitize_request_id(raw: str | None) -> str:
    if raw and _REQUEST_ID_RE.match(raw):
        return raw
    return new_id()


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=False)


class _ResponseMode(_Strict):
    wait: bool = False
    stream: bool = False


class RunTurnRequest(_ResponseMode):
    session_id: str = _ID_FIELD
    user_message: str = Field(min_length=1, max_length=100_000)
    attachment_ids: list[str] = Field(default_factory=list, max_length=20)
    parent_node_id: str | None = Field(default=None, max_length=128)
    #: start a new root node on a fresh branch (edit of the first message)
    fork_from_root: bool = False
    #: opaque UI options for the consumer's TurnPlanner (spec §18)
    client_options: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _fork_xor_parent(self) -> RunTurnRequest:
        if self.fork_from_root and self.parent_node_id is not None:
            raise ValueError("fork_from_root and parent_node_id are mutually exclusive")
        return self

    @field_validator("client_options")
    @classmethod
    def _bounded_options(cls, value: dict[str, Any]) -> dict[str, Any]:
        try:
            return validate_client_options(value)
        except ValidationError as exc:
            raise ValueError(str(exc)) from exc


class ResumeTurnRequest(_ResponseMode):
    session_id: str = _ID_FIELD


class HitlAnswerRequest(_ResponseMode):
    session_id: str = _ID_FIELD
    turn_id: str = _ID_FIELD
    #: free-text reply / feedback; may be empty when an explicit ``decision`` is given
    answer: str = Field(default="", max_length=10_000)
    #: explicit 3-way choice; authoritative over any reading of ``answer``
    decision: Literal["approve", "reject", "cancel"] | None = None

    @model_validator(mode="after")
    def _answer_or_decision(self) -> HitlAnswerRequest:
        if self.decision is None and not self.answer.strip():
            raise ValueError("answer must be non-empty unless a decision is given")
        return self


class CancelTurnRequest(_Strict):
    session_id: str = _ID_FIELD


# --------------------------------------------------------------------------- helpers


def format_sse(event: StreamEvent) -> str:
    data = json.dumps(event.to_dict(), ensure_ascii=False, default=str)
    head = f"id: {event.event_id}\n" if event.event_id else ""
    return f"{head}event: {event.event_type.value}\ndata: {data}\n\n"


def _result_body(result: TurnResult) -> dict[str, Any]:
    return {
        "session_id": result.session_id,
        "turn_id": result.turn_id,
        "status": "finished",
        "outcome": result.outcome.value,
        "final_text": result.final_text,
        "iterations": result.iterations,
        "error": result.error,
        "recovered_turn_id": result.recovered_turn_id,
        "follow_up_turn_ids": [f.turn_id for f in result.follow_ups],
    }


def _status_for(exc: Exception) -> tuple[int, str]:
    if isinstance(exc, AuthenticationError):
        return 401, "authentication required"
    if isinstance(exc, PermissionDeniedError):
        return 403, "forbidden"
    if isinstance(exc, NotFoundError):
        return 404, "not found"  # cross-tenant access is indistinguishable from absence
    if isinstance(exc, ValidationError):
        return 422, str(exc) or "invalid request"
    if isinstance(exc, ConcurrencyConflictError | InvalidStateTransitionError):
        return 409, str(exc) or "conflict"
    if isinstance(exc, RateLimitExceededError):
        return 429, str(exc) or "too many requests"
    if isinstance(exc, AdapterUnavailableError):
        return 503, "a dependency is unavailable"
    if isinstance(exc, HarnessError):
        return 400, str(exc) or type(exc).__name__
    return 500, "internal error"


_STREAM_END = object()
_STREAM_QUEUE_MAXSIZE = 2_000


async def _turn_event_stream(
    bus: RealtimeBusPort,
    auth: AuthContext,
    session_id: str,
    turn_id: str,
    *,
    keepalive_seconds: float,
    max_seconds: float,
) -> AsyncIterator[str]:
    """SSE frames for one turn; replays from the buffer start so nothing is missed."""
    queue: asyncio.Queue[StreamEvent | BaseException | object] = asyncio.Queue(
        maxsize=_STREAM_QUEUE_MAXSIZE
    )

    async def pump() -> None:
        cancelled = False
        try:
            async for event in bus.replay_and_stream(auth, session_id, None):
                await queue.put(event)
        except asyncio.CancelledError:
            cancelled = True
            raise
        except BaseException as exc:  # surface bus failures to the client
            await queue.put(exc)
        finally:
            if not cancelled:
                await queue.put(_STREAM_END)

    task = asyncio.ensure_future(pump())
    loop = asyncio.get_running_loop()
    deadline = loop.time() + max_seconds
    try:
        while loop.time() < deadline:
            try:
                item = await asyncio.wait_for(queue.get(), keepalive_seconds)
            except TimeoutError:
                yield ": keep-alive\n\n"
                continue
            if item is _STREAM_END:
                return
            if isinstance(item, BaseException):
                logger.warning("turn stream for %s aborted: %r", session_id, item)
                yield (
                    "event: error\ndata: " + json.dumps({"message": "stream unavailable"}) + "\n\n"
                )
                return
            assert isinstance(item, StreamEvent)
            if item.turn_id != turn_id:
                continue
            yield format_sse(item)
            if item.event_type in TERMINAL_EVENTS:
                return
    finally:
        task.cancel()
        with contextlib.suppress(BaseException):
            await task


# --------------------------------------------------------------------------- app factory


def create_main_agent_app(
    service: TurnService,
    authenticator: Authenticator,
    *,
    bus: RealtimeBusPort | None = None,
    title: str = "main-agent",
    version: str = "0.1.0",
    lifespan: Callable[[FastAPI], AbstractAsyncContextManager[None]] | None = None,
    wait_timeout_seconds: float = 600.0,
    stream_keepalive_seconds: float = 15.0,
    stream_max_seconds: float = 3_600.0,
) -> FastAPI:
    app = FastAPI(title=title, version=version, lifespan=lifespan)
    app.state.turn_service = service
    app.state.authenticator = authenticator

    @app.exception_handler(HarnessError)
    async def _harness_error(request: Request, exc: HarnessError) -> JSONResponse:
        status, detail = _status_for(exc)
        if status >= 500:
            logger.error("request failed: %r", exc)
        headers: dict[str, str] | None = None
        if status == 401:
            headers = {"WWW-Authenticate": "Bearer"}
        elif isinstance(exc, RateLimitExceededError):
            headers = {"Retry-After": str(max(1, int(exc.retry_after_seconds)))}
        return JSONResponse({"detail": detail}, status_code=status, headers=headers)

    @app.exception_handler(TimeoutError)
    async def _timeout(request: Request, exc: TimeoutError) -> JSONResponse:
        return JSONResponse(
            {"detail": "the turn is still running; follow the session stream"}, status_code=504
        )

    @app.middleware("http")
    async def _request_id(request: Request, call_next: Any) -> Any:
        request.state.request_id = _sanitize_request_id(request.headers.get("x-request-id"))
        response = await call_next(request)
        response.headers["X-Request-ID"] = request.state.request_id
        return response

    async def authenticated(request: Request) -> AuthContext:
        return await authenticator.authenticate(
            request.headers.get("authorization"),
            request_id=getattr(request.state, "request_id", None),
        )

    def _wants_sse(request: Request, mode: _ResponseMode) -> bool:
        return mode.stream or "text/event-stream" in request.headers.get("accept", "")

    def _require_stream_bus(request: Request, mode: _ResponseMode) -> None:
        if _wants_sse(request, mode) and bus is None:
            raise ValidationError("streaming is not available on this deployment")

    async def respond(
        request: Request,
        auth: AuthContext,
        accepted: TurnAccepted,
        mode: _ResponseMode,
    ) -> Any:
        if _wants_sse(request, mode):
            if bus is None:
                raise ValidationError("streaming is not available on this deployment")
            return StreamingResponse(
                _turn_event_stream(
                    bus,
                    auth,
                    accepted.session_id,
                    accepted.turn_id,
                    keepalive_seconds=stream_keepalive_seconds,
                    max_seconds=stream_max_seconds,
                ),
                media_type="text/event-stream",
                headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
            )
        if mode.wait:
            result = await service.wait(
                auth, accepted.turn_id, timeout_seconds=wait_timeout_seconds
            )
            return _result_body(result)
        return JSONResponse(
            {
                "session_id": accepted.session_id,
                "turn_id": accepted.turn_id,
                "status": "accepted",
            },
            status_code=202,
        )

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok", "service": title, "version": version}

    @app.post("/internal/v1/turns/run")
    async def run_turn(
        body: RunTurnRequest, request: Request, auth: AuthContext = Depends(authenticated)
    ) -> Any:
        _require_stream_bus(request, body)
        accepted = await service.start_turn(
            auth,
            RunTurnCommand(
                session_id=body.session_id,
                content=body.user_message,
                parent_node_id=body.parent_node_id,
                fork_from_root=body.fork_from_root,
                attachment_ids=tuple(body.attachment_ids),
                client_options=body.client_options,
            ),
        )
        return await respond(request, auth, accepted, body)

    @app.post("/internal/v1/turns/resume")
    async def resume_turn(
        body: ResumeTurnRequest, request: Request, auth: AuthContext = Depends(authenticated)
    ) -> Any:
        _require_stream_bus(request, body)
        accepted = await service.resume_turn(auth, body.session_id)
        if accepted is None:
            return {"session_id": body.session_id, "turn_id": None, "status": "nothing_to_resume"}
        return await respond(request, auth, accepted, body)

    @app.post("/internal/v1/turns/hitl")
    async def submit_hitl(
        body: HitlAnswerRequest, request: Request, auth: AuthContext = Depends(authenticated)
    ) -> Any:
        _require_stream_bus(request, body)
        accepted = await service.submit_hitl_response(
            auth, body.session_id, body.turn_id, body.answer, decision=body.decision
        )
        return await respond(request, auth, accepted, body)

    @app.post("/internal/v1/turns/cancel")
    async def cancel_turn(
        body: CancelTurnRequest, auth: AuthContext = Depends(authenticated)
    ) -> Any:
        await service.cancel_turn(auth, body.session_id)
        return JSONResponse(
            {"session_id": body.session_id, "status": "cancel_requested"}, status_code=202
        )

    return app
