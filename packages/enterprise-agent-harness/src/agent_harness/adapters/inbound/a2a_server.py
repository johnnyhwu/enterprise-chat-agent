"""Google A2A server inbound adapter for Domain Agents (spec §2.1 #3, §3.3, §9 line 5).

Endpoints
---------
``GET  /.well-known/agent.json``   Agent Card (also ``/.well-known/agent-card.json``)
``GET  /health``                   liveness probe
``POST /a2a``                      JSON-RPC 2.0

JSON-RPC methods
----------------
``tasks/send`` / ``message/send``               run the task, return a ``Task`` object
``tasks/sendSubscribe`` / ``message/stream``    run the task, stream SSE events:

    task(submitted) -> status-update(working, thinking text)* ->
    artifact-update(answer text + data parts) -> status-update(completed|failed, final)

``tasks/get`` / ``tasks/cancel``                ``-32001`` (stateless per-query agents
                                                keep no task store)

Security: the caller's SSO token arrives as ``Authorization: Bearer`` and is turned into
a verified ``AuthContext`` (plus AAA capabilities) by the shared :class:`Authenticator`
*before* the body is even parsed. The agent additionally requires the caller to hold an
AAA grant for this agent (defence in depth). ``user_id`` is never read from the payload.
Working-state messages are the agent's *thinking*: the Main Agent's A2A client forwards
them straight to the session SSE stream, bypassing the Main Agent LLM context.
"""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import json
import logging
import re
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlparse

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

from agent_harness.adapters.inbound.auth import Authenticator
from agent_harness.adapters.outbound._common import PermissionDeniedError
from agent_harness.domain.artifact import EvidenceItem, PresignedTicket, TicketMethod
from agent_harness.domain.auth import AuthContext
from agent_harness.domain.common import new_id, utcnow
from agent_harness.domain.errors import AuthenticationError, HarnessError

__all__ = [
    "A2ATaskContext",
    "A2ATaskHandler",
    "A2ATaskResult",
    "AgentCard",
    "AgentSkillCard",
    "JSONRPC_ERRORS",
    "create_a2a_app",
]

logger = logging.getLogger(__name__)

A2A_PROTOCOL_VERSION = "0.2.5"
SEND_METHODS = frozenset({"message/send", "tasks/send"})
STREAM_METHODS = frozenset({"message/stream", "tasks/sendSubscribe"})
TASK_METHODS = frozenset({"tasks/get", "tasks/cancel", "tasks/resubscribe"})
MAX_THINKING_CHARS = 4_000
MAX_BODY_BYTES = 1024 * 1024
_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9._\-]{1,128}\Z")


def _sanitize_request_id(raw: str | None) -> str:
    if raw and _REQUEST_ID_RE.match(raw):
        return raw
    return new_id()


JSONRPC_ERRORS = {
    "parse": -32700,
    "invalid_request": -32600,
    "method_not_found": -32601,
    "invalid_params": -32602,
    "internal": -32603,
    "task_not_found": -32001,
}


# =========================================================================== models


@dataclass(frozen=True, slots=True)
class AgentSkillCard:
    id: str
    name: str
    description: str
    tags: tuple[str, ...] = ()
    examples: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class AgentCard:
    name: str
    description: str
    version: str = "1.0.0"
    url: str = ""  # public A2A endpoint; derived from the request when empty
    skills: tuple[AgentSkillCard, ...] = ()
    organization: str = "Enterprise AI Platform"
    documentation_url: str | None = None

    def to_dict(self, base_url: str) -> dict[str, Any]:
        url = self.url or base_url.rstrip("/") + "/a2a"
        card: dict[str, Any] = {
            "name": self.name,
            "description": self.description,
            "url": url,
            "version": self.version,
            "protocolVersion": A2A_PROTOCOL_VERSION,
            "preferredTransport": "JSONRPC",
            "provider": {"organization": self.organization},
            "capabilities": {
                "streaming": True,
                "pushNotifications": False,
                "stateTransitionHistory": False,
            },
            "defaultInputModes": ["text/plain"],
            "defaultOutputModes": ["text/plain", "application/json"],
            "skills": [
                {
                    "id": s.id,
                    "name": s.name,
                    "description": s.description,
                    "tags": list(s.tags),
                    "examples": list(s.examples),
                }
                for s in self.skills
            ],
            "securitySchemes": {"sso": {"type": "http", "scheme": "bearer", "bearerFormat": "JWT"}},
            "security": [{"sso": []}],
        }
        if self.documentation_url:
            card["documentationUrl"] = self.documentation_url
        return card


ThinkingEmitter = Callable[[str], Awaitable[None]]


@dataclass(slots=True)
class A2ATaskContext:
    """What a task handler gets: the query, the one-time upload ticket, a thinking emitter."""

    task_id: str
    context_id: str
    query: str
    metadata: Mapping[str, Any] = field(default_factory=dict)
    upload_ticket: PresignedTicket | None = None
    _emit: ThinkingEmitter | None = None

    async def emit_thinking(self, text: str) -> None:
        if self._emit is not None and isinstance(text, str) and text.strip():
            await self._emit(text[:MAX_THINKING_CHARS])


@dataclass(frozen=True, slots=True)
class A2ATaskResult:
    text: str
    evidences: tuple[EvidenceItem, ...] = ()
    artifact_ids: tuple[str, ...] = ()
    data: Mapping[str, Any] = field(default_factory=dict)


A2ATaskHandler = Callable[[AuthContext, A2ATaskContext], Awaitable[A2ATaskResult]]


class _RpcError(Exception):
    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


# =========================================================================== wire helpers


def _rpc_error(rpc_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": rpc_id, "error": {"code": code, "message": message}}


def _rpc_result(rpc_id: Any, result: Mapping[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": rpc_id, "result": dict(result)}


def _sse(payload: Mapping[str, Any]) -> str:
    return f"data: {json.dumps(payload, ensure_ascii=False, default=str)}\n\n"


def _text_message(text: str, *, role: str = "agent") -> dict[str, Any]:
    return {
        "role": role,
        "kind": "message",
        "messageId": new_id(),
        "parts": [{"kind": "text", "text": text}],
    }


def _parts_text(parts: Any) -> str:
    texts: list[str] = []
    for part in parts or []:
        if isinstance(part, Mapping) and (part.get("kind") or part.get("type")) == "text":
            value = part.get("text")
            if isinstance(value, str):
                texts.append(value)
    return "\n".join(texts)


def _is_blocked_ticket_host(host: str) -> bool:
    if host == "169.254.169.254":
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return ip.is_link_local


def _parse_ticket(raw: Any) -> PresignedTicket | None:
    if not isinstance(raw, Mapping):
        return None
    try:
        method = TicketMethod(str(raw.get("method", "PUT")).upper())
        if method is not TicketMethod.PUT:
            return None
        url, key = raw["url"], raw["object_key"]
        if not isinstance(url, str) or not isinstance(key, str) or not url or not key:
            return None
        parsed = urlparse(url)
        if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
            logger.warning("ignoring upload ticket with disallowed URL scheme/host")
            return None
        if _is_blocked_ticket_host(parsed.hostname):
            logger.warning("ignoring upload ticket targeting blocked link-local/metadata host")
            return None
        expires_at = datetime.fromisoformat(str(raw["expires_at"]))
        if expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=UTC)
        if expires_at <= utcnow():
            logger.warning("ignoring expired upload ticket in A2A metadata")
            return None
        aid = raw.get("artifact_id")
        return PresignedTicket(
            url=url,
            method=method,
            object_key=key,
            expires_at=expires_at,
            artifact_id=aid if isinstance(aid, str) else None,
        )
    except (KeyError, ValueError, TypeError):
        logger.warning("ignoring malformed upload ticket in A2A metadata")
        return None


def _evidence_dict(ev: EvidenceItem) -> dict[str, Any]:
    return {
        "title": ev.source_title,
        "locator": ev.source_locator,
        "excerpt": ev.excerpt,
        "source_type": ev.source_type.value,
    }


def _result_parts(result: A2ATaskResult) -> list[dict[str, Any]]:
    parts: list[dict[str, Any]] = [{"kind": "text", "text": result.text}]
    for aid in result.artifact_ids:
        parts.append({"kind": "data", "data": {"artifact_id": aid}})
    extra: dict[str, Any] = dict(result.data)
    if result.evidences:
        extra["evidences"] = [_evidence_dict(e) for e in result.evidences]
    if extra:
        parts.append({"kind": "data", "data": extra})
    return parts


def _public_error(exc: BaseException) -> str:
    if isinstance(exc, PermissionDeniedError):
        return "permission denied"
    if isinstance(exc, TimeoutError):
        return "the agent timed out"
    if isinstance(exc, HarnessError):
        return str(exc) or type(exc).__name__
    return f"internal error ({type(exc).__name__})"


def _parse_task(params: Any, max_query_chars: int) -> A2ATaskContext:
    if not isinstance(params, Mapping):
        raise _RpcError(JSONRPC_ERRORS["invalid_params"], "params must be an object")
    message = params.get("message")
    if not isinstance(message, Mapping):
        raise _RpcError(JSONRPC_ERRORS["invalid_params"], "params.message is required")
    query = _parts_text(message.get("parts")).strip()
    if not query:
        raise _RpcError(JSONRPC_ERRORS["invalid_params"], "message has no text part")
    if len(query) > max_query_chars:
        raise _RpcError(JSONRPC_ERRORS["invalid_params"], "message text is too long")
    metadata: dict[str, Any] = {}
    for source in (message.get("metadata"), params.get("metadata")):
        if isinstance(source, Mapping):
            metadata.update(source)
    raw_ticket = metadata.pop("upload_ticket", None)
    task_id = params.get("id") or message.get("taskId") or new_id()
    context_id = message.get("contextId") or params.get("sessionId") or new_id()
    return A2ATaskContext(
        task_id=str(task_id)[:128],
        context_id=str(context_id)[:128],
        query=query,
        metadata=metadata,
        upload_ticket=_parse_ticket(raw_ticket),
    )


def _task_object(
    ctx: A2ATaskContext, state: str, result: A2ATaskResult | None, error: str | None
) -> dict[str, Any]:
    status: dict[str, Any] = {"state": state}
    if error is not None:
        status["message"] = _text_message(error)
    task: dict[str, Any] = {
        "kind": "task",
        "id": ctx.task_id,
        "contextId": ctx.context_id,
        "status": status,
        "artifacts": [],
    }
    if result is not None:
        task["artifacts"] = [
            {"artifactId": new_id(), "name": "answer", "parts": _result_parts(result)}
        ]
    return task


# =========================================================================== app factory


def create_a2a_app(
    card: AgentCard,
    handler: A2ATaskHandler,
    authenticator: Authenticator,
    *,
    enforce_agent_grant: bool = True,
    task_timeout_seconds: float = 300.0,
    max_query_chars: int = 50_000,
    lifespan: Callable[[FastAPI], AbstractAsyncContextManager[None]] | None = None,
) -> FastAPI:
    app = FastAPI(title=card.name, version=card.version, lifespan=lifespan)
    app.state.agent_card = card

    @app.get("/.well-known/agent.json")
    @app.get("/.well-known/agent-card.json")
    async def agent_card(request: Request) -> dict[str, Any]:
        return card.to_dict(str(request.base_url))

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok", "agent": card.name}

    @app.post("/a2a")
    async def a2a(request: Request) -> Any:
        request_id = _sanitize_request_id(request.headers.get("x-request-id"))
        try:
            auth = await authenticator.authenticate(
                request.headers.get("authorization"),
                request_id=request_id,
            )
        except AuthenticationError:
            return JSONResponse(
                {"detail": "authentication required"},
                status_code=401,
                headers={"WWW-Authenticate": "Bearer"},
            )
        if enforce_agent_grant and not auth.capabilities.allows_agent(card.name):
            return JSONResponse({"detail": "forbidden"}, status_code=403)

        raw = await request.body()
        if len(raw) > MAX_BODY_BYTES:
            return JSONResponse(_rpc_error(None, JSONRPC_ERRORS["invalid_request"], "too large"))
        try:
            body = json.loads(raw)
        except ValueError:
            return JSONResponse(_rpc_error(None, JSONRPC_ERRORS["parse"], "parse error"))
        if (
            not isinstance(body, Mapping)
            or body.get("jsonrpc") != "2.0"
            or not isinstance(body.get("method"), str)
        ):
            rpc_id = body.get("id") if isinstance(body, Mapping) else None
            return JSONResponse(
                _rpc_error(rpc_id, JSONRPC_ERRORS["invalid_request"], "invalid request")
            )
        rpc_id, method = body.get("id"), body["method"]
        if method in TASK_METHODS:
            return JSONResponse(
                _rpc_error(rpc_id, JSONRPC_ERRORS["task_not_found"], "task not found")
            )
        if method not in SEND_METHODS | STREAM_METHODS:
            return JSONResponse(
                _rpc_error(rpc_id, JSONRPC_ERRORS["method_not_found"], "method not found")
            )
        try:
            ctx = _parse_task(body.get("params"), max_query_chars)
        except _RpcError as exc:
            return JSONResponse(_rpc_error(rpc_id, exc.code, exc.message))

        if method in SEND_METHODS:
            return JSONResponse(await _run_blocking(auth, ctx, rpc_id))
        return StreamingResponse(
            _run_streaming(auth, ctx, rpc_id),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    async def _run_blocking(auth: AuthContext, ctx: A2ATaskContext, rpc_id: Any) -> dict:
        try:
            async with asyncio.timeout(task_timeout_seconds):
                result = await handler(auth, ctx)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("A2A task %s failed: %r", ctx.task_id, exc)
            return _rpc_result(rpc_id, _task_object(ctx, "failed", None, _public_error(exc)))
        return _rpc_result(rpc_id, _task_object(ctx, "completed", result, None))

    async def _run_streaming(
        auth: AuthContext, ctx: A2ATaskContext, rpc_id: Any
    ) -> AsyncIterator[str]:
        queue: asyncio.Queue[str] = asyncio.Queue()
        ctx._emit = queue.put
        yield _sse(_rpc_result(rpc_id, _task_object(ctx, "submitted", None, None)))

        async def run() -> A2ATaskResult:
            async with asyncio.timeout(task_timeout_seconds):
                return await handler(auth, ctx)

        runner = asyncio.ensure_future(run())
        try:
            while not runner.done() or not queue.empty():
                if queue.empty():
                    getter = asyncio.ensure_future(queue.get())
                    await asyncio.wait({runner, getter}, return_when=asyncio.FIRST_COMPLETED)
                    if not getter.done():
                        getter.cancel()
                        with contextlib.suppress(asyncio.CancelledError):
                            await getter
                        continue
                    text = getter.result()
                else:
                    text = queue.get_nowait()
                yield _sse(_rpc_result(rpc_id, _status(ctx, "working", text, final=False)))
            try:
                result = runner.result()
            except Exception as exc:
                logger.warning("A2A task %s failed: %r", ctx.task_id, exc)
                yield _sse(
                    _rpc_result(rpc_id, _status(ctx, "failed", _public_error(exc), final=True))
                )
                return
            yield _sse(
                _rpc_result(
                    rpc_id,
                    {
                        "kind": "artifact-update",
                        "taskId": ctx.task_id,
                        "contextId": ctx.context_id,
                        "artifact": {
                            "artifactId": new_id(),
                            "name": "answer",
                            "parts": _result_parts(result),
                        },
                        "lastChunk": True,
                    },
                )
            )
            yield _sse(_rpc_result(rpc_id, _status(ctx, "completed", None, final=True)))
        finally:
            if not runner.done():  # client went away: stop the work
                runner.cancel()
                with contextlib.suppress(BaseException):
                    await runner

    return app


def _status(ctx: A2ATaskContext, state: str, text: str | None, *, final: bool) -> dict[str, Any]:
    status: dict[str, Any] = {"state": state}
    if text:
        status["message"] = _text_message(text)
    return {
        "kind": "status-update",
        "taskId": ctx.task_id,
        "contextId": ctx.context_id,
        "status": status,
        "final": final,
    }
