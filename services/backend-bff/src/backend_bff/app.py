"""Backend BFF: REST + SSE API for the Web UI (spec §2.1 #1, §5, §8.2, §9, §10.3).

Responsibilities: verify SSO tokens, session / tree / branch queries, Pending Queue
CRUD, cancel & force-steer signals, Smart Upload Router, artifact access, per-user
concurrency protection and the ``Last-Event-ID`` replayable SSE stream. It contains
no agent reasoning: turns are handed to a :class:`TurnDispatcher`.

Every handler derives identity from the verified bearer token only; foreign
resources are reported as ``404`` so tenants cannot probe each other.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import urllib.parse
from collections.abc import AsyncIterator, Callable, Iterable, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Annotated, Any, Protocol

import httpx
from agent_harness.adapters.outbound.fast_upload_ingestion import (
    FastUploadIngestionAdapter,
    UnsupportedMediaError,
    UploadTooLargeError,
)
from agent_harness.adapters.outbound.minio_artifact import guess_content_type, safe_filename
from agent_harness.adapters.outbound.phase2_stores import (
    InMemoryEventInboxAdapter,
    InMemoryOutboxAdapter,
    InMemoryTimerStoreAdapter,
    compute_next_cron_run,
)
from agent_harness.adapters.outbound.token_cipher import AesGcmTokenCipher
from agent_harness.application.always_on_worker import AlwaysOnWorker
from agent_harness.application.attachments import load_upload_meta
from agent_harness.application.context_assembler import FROZEN_CONTEXT_KEY
from agent_harness.application.orchestrator import validate_client_options
from agent_harness.domain.artifact import (
    ArtifactRef,
    AttachmentStatus,
    normalize_unicode_filename,
)
from agent_harness.domain.auth import AuthContext
from agent_harness.domain.common import new_id, utcnow
from agent_harness.domain.errors import (
    ArtifactNotFoundError,
    AuthenticationError,
    ConcurrencyConflictError,
    HarnessError,
    InvalidStateTransitionError,
    NodeNotFoundError,
    NotFoundError,
    ValidationError,
)
from agent_harness.domain.events import StreamEvent, StreamEventType
from agent_harness.domain.execution import IngestionJob
from agent_harness.domain.pending_queue import InjectionMode, PendingInput, PendingStatus
from agent_harness.domain.runtime import (
    InboxEvent,
    OutboxNotification,
    RunMode,
    SessionPolicy,
    TimerKind,
    TimerSpec,
    TimerStatus,
)
from agent_harness.domain.session import NodeType, Session, SessionBranch, SessionNode, TurnStatus
from agent_harness.tools.always_on import (
    CRON_GAP_SAMPLE_FIRINGS,
    DEFAULT_MAX_ACTIVE_TIMERS,
    DEFAULT_MIN_CRON_INTERVAL_SECONDS,
    MAX_FOLLOWUP_DELAY_SECONDS,
)
from fastapi import Depends, FastAPI, File, Query, Request, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field, field_validator

from backend_bff import __version__
from backend_bff.auth import (
    Authenticator,
    DemoTokenVerifier,
    Principal,
    TokenVerifier,
)
from backend_bff.dispatcher import (
    DispatchError,
    HitlDecisionValue,
    HttpMainAgentDispatcher,
    InProcessMainAgentDispatcher,
    TurnDispatcher,
    TurnRequest,
    merge_pending,
    take_leftover_pending,
)
from backend_bff.runtime import (
    BffRuntime,
    BffSettings,
    build_memory_runtime,
    build_postgres_runtime,
)

logger = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).parent / "static"
API = "/api/v1"
MAX_CONTENT_CHARS = 100_000
MAX_UI_TEXT_CHARS = 8_000
MAX_PREVIEW_BYTES = 64 * 1024

INSTANT_EXTENSIONS = frozenset(
    {".csv", ".json", ".txt", ".md", ".py", ".log", ".tsv", ".png", ".jpg", ".jpeg", ".webp"}
)
DOCLING_EXTENSIONS = frozenset({".pdf", ".docx", ".pptx", ".xlsx"})
TEXT_EXTENSIONS = frozenset({".csv", ".json", ".txt", ".md", ".py", ".log", ".tsv"})
#: raster types a browser may render inline (``<img>``); everything else downloads
INLINE_IMAGE_TYPES = frozenset({"image/png", "image/jpeg", "image/gif", "image/webp"})
_UPLOAD_DIR_RE = re.compile(r"^/uploads/([^/]+)/")
_EVENT_ID_RE = re.compile(r"^[0-9]{1,20}(-[0-9]{1,20})?$")

OrchestratorFactory = Callable[[BffRuntime, BffSettings], Any]


class ServiceError(Exception):
    def __init__(self, status_code: int, detail: str) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


# =============================================================================== schemas


class _Body(BaseModel):
    # Unknown fields (e.g. a forged ``user_id``) are ignored, never trusted.
    model_config = ConfigDict(extra="ignore")


class CreateSessionBody(_Body):
    title: str | None = Field(default=None, max_length=200)


class MessageBody(_Body):
    content: str = Field(min_length=1, max_length=MAX_CONTENT_CHARS)
    attachment_ids: list[str] = Field(default_factory=list, max_length=20)
    #: opaque UI options (data sources, mode, style …) forwarded to the Main Agent's
    #: TurnPlanner; a small JSON object, never identity (spec §18)
    client_options: dict[str, Any] = Field(default_factory=dict)

    @field_validator("client_options")
    @classmethod
    def _bounded_options(cls, value: dict[str, Any]) -> dict[str, Any]:
        try:
            return validate_client_options(value)
        except ValidationError as exc:
            raise ValueError(str(exc)) from exc


class EditBody(MessageBody):
    node_id: str | None = None  # the user message being edited
    parent_node_id: str | None = None  # or: branch directly from this node


class QueueBody(MessageBody):
    injection_mode: InjectionMode = InjectionMode.NEXT_ITER


class QueuePatchBody(_Body):
    content: str | None = Field(default=None, min_length=1, max_length=MAX_CONTENT_CHARS)
    injection_mode: InjectionMode | None = None
    force_steer: bool = False


class HitlBody(_Body):
    answer: str | None = Field(default=None, max_length=10_000)
    choice: str | None = Field(default=None, max_length=10_000)
    #: explicit 3-way choice; authoritative over any reading of ``answer`` / ``choice``
    decision: HitlDecisionValue | None = None


# =============================================================================== state


@dataclass(slots=True)
class BffState:
    settings: BffSettings
    authenticator: Authenticator
    runtime: BffRuntime | None = None
    dispatcher: TurnDispatcher | None = None
    verifier: TokenVerifier | None = None
    phase2: Phase2Gateway | None = None
    phase2_factory: Callable[[], Phase2Gateway] | None = None

    @property
    def rt(self) -> BffRuntime:
        if self.runtime is None:
            raise ServiceError(503, "service is starting")
        return self.runtime

    @property
    def disp(self) -> TurnDispatcher:
        if self.dispatcher is None:
            raise ServiceError(503, "service is starting")
        return self.dispatcher

    @property
    def p2(self) -> Phase2Gateway:
        if self.phase2 is None:
            if self.phase2_factory is None or (
                self.runtime is None and self.settings.dispatch_mode != "http"
            ):
                raise ServiceError(503, "service is starting")
            self.phase2 = self.phase2_factory()
        return self.phase2


def _state(request: Request) -> BffState:
    return request.app.state.bff


async def current_principal(request: Request) -> Principal:
    return await _state(request).authenticator.authenticate(request, allow_query_token=False)


async def stream_principal(request: Request) -> Principal:
    """EventSource cannot send headers: the SSE endpoint also accepts ``?token=``."""
    return await _state(request).authenticator.authenticate(request, allow_query_token=True)


async def phase2_principal(request: Request) -> Principal:
    """Phase 2 endpoints accept ``Authorization: Bearer`` or the ``X-SSO-Token`` header."""
    state = _state(request)
    sso = request.headers.get("x-sso-token", "").strip()
    if request.headers.get("authorization") or not sso or state.verifier is None:
        return await state.authenticator.authenticate(request, allow_query_token=False)
    principal = await state.verifier.verify(sso)
    if not isinstance(principal, Principal):
        raise AuthenticationError("token verifier returned an invalid principal")
    permissions = state.runtime.permissions if state.runtime is not None else None
    if permissions is not None:
        try:
            caps = await permissions.resolve_capabilities(principal.auth)
        except HarnessError as exc:
            raise AuthenticationError("unable to resolve capabilities") from exc
        principal = principal.with_capabilities(caps)
    return principal


CurrentPrincipal = Annotated[Principal, Depends(current_principal)]
Phase2Principal = Annotated[Principal, Depends(phase2_principal)]
StreamPrincipal = Annotated[Principal, Depends(stream_principal)]
State = Annotated[BffState, Depends(_state)]


# =============================================================================== serialisers


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def session_json(session: Session, *, busy: bool = False) -> dict[str, Any]:
    return {
        "id": session.id,
        "title": session.title,
        "status": session.status.value,
        "is_running": busy or session.status is TurnStatus.RUNNING,
        "active_leaf_id": session.active_leaf_id,
        "active_turn_id": session.active_turn_id,
        "revision": session.revision,
        "created_at": _iso(session.created_at),
        "updated_at": _iso(session.updated_at),
    }


def _clip(value: Any) -> Any:
    if isinstance(value, str) and len(value) > MAX_UI_TEXT_CHARS:
        return value[:MAX_UI_TEXT_CHARS] + " …[truncated]"
    return value


def node_json(node: SessionNode) -> dict[str, Any]:
    # Only bulky tool output is clipped: user / assistant text is shown verbatim (an
    # assistant answer may end in a large ag-chart / ag-grid fence that must stay closed).
    payload = {k: v for k, v in node.payload.items() if k != FROZEN_CONTEXT_KEY}
    if node.node_type is NodeType.TOOL_RESULT and "content" in payload:
        payload["content"] = _clip(payload["content"])
    return {
        "id": node.id,
        "parent_id": node.parent_id,
        "branch_id": node.branch_id,
        "node_type": node.node_type.value,
        "payload": payload,
        "created_at": _iso(node.created_at),
    }


def branch_json(branch: SessionBranch) -> dict[str, Any]:
    return {
        "branch_id": branch.branch_id,
        "fork_node_id": branch.fork_node_id,
        "head_node_id": branch.head_node_id,
        "leaf_node_id": branch.leaf_node_id,
        "node_count": branch.node_count,
        "is_active": branch.is_active,
    }


def pending_json(item: PendingInput) -> dict[str, Any]:
    return {
        "id": item.id,
        "session_id": item.session_id,
        "content": item.content,
        "injection_mode": item.injection_mode.value,
        "status": item.status.value,
        "attachment_ids": list(item.attachment_ids),
        "consumed_by_turn_id": item.consumed_by_turn_id,
        "created_at": _iso(item.created_at),
        "updated_at": _iso(item.updated_at),
    }


def artifact_json(ref: ArtifactRef) -> dict[str, Any]:
    return {
        "id": ref.artifact_id,
        "session_id": ref.session_id,
        "branch_id": ref.branch_id,
        "node_id": ref.node_id,
        "virtual_path": ref.virtual_path,
        "filename": ref.virtual_path.rsplit("/", 1)[-1],
        "content_type": ref.content_type,
        "size_bytes": ref.size_bytes,
        "sha256": ref.sha256,
        "storage_backend": ref.storage_backend.value,
        "status": ref.ingest_status.value,
        "created_at": _iso(ref.created_at),
        "expires_at": _iso(ref.expires_at),
    }


def is_derived_upload_output(ref: ArtifactRef, artifact_ids: set[str]) -> bool:
    """Lane outputs live under ``/uploads/{source_artifact_id}/`` (meta, profile, display…)."""
    m = _UPLOAD_DIR_RE.match(ref.virtual_path)
    return m is not None and m.group(1) in artifact_ids and m.group(1) != ref.artifact_id


def _content_disposition(disposition: str, filename: str) -> str:
    """Format RFC 5987 ``Content-Disposition`` with an ASCII fallback + UTF-8 filename*."""
    ascii_fallback = "".join(
        ch if 0x20 <= ord(ch) < 0x7F and ch not in ('"', "\\") else "_" for ch in filename
    ).strip(" .")
    if not ascii_fallback or all(ch == "_" for ch in ascii_fallback):
        _, dot, ext = filename.rpartition(".")
        ascii_ext = "".join(ch for ch in ext if ch.isascii() and ch.isalnum()) if dot else ""
        ascii_fallback = f"file.{ascii_ext}" if ascii_ext else "file"
    encoded = urllib.parse.quote(filename, safe="")
    return f"{disposition}; filename=\"{ascii_fallback}\"; filename*=UTF-8''{encoded}"


def _content_response(ref: ArtifactRef, data: bytes, *, inline: bool) -> Response:
    """Authenticated file response; ``inline`` only for safe raster images."""
    name = safe_filename(ref.virtual_path.rsplit("/", 1)[-1])
    media_type = ref.content_type or "application/octet-stream"
    headers = {
        "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": "default-src 'none'; sandbox",
    }
    if inline and media_type in INLINE_IMAGE_TYPES:
        headers["Content-Disposition"] = _content_disposition("inline", name)
        headers["Cache-Control"] = "private, max-age=3600"
    else:
        headers["Content-Disposition"] = _content_disposition("attachment", name)
        headers["Cache-Control"] = "private, no-store"
    return Response(data, media_type=media_type, headers=headers)


def sse_frame(event: StreamEvent) -> str:
    body = event.to_dict()
    body["created_at"] = _iso(event.created_at)
    data = json.dumps(body, ensure_ascii=False, default=str)
    return f"id: {event.event_id}\ndata: {data}\n\n"


# =============================================================================== helpers


async def _owned_session(rt: BffRuntime, auth: AuthContext, sid: str) -> Session:
    return await rt.sessions.get_session(auth, sid)  # raises SessionNotFoundError


async def load_tree(rt: BffRuntime, auth: AuthContext, sid: str) -> dict[str, Any]:
    session = await _owned_session(rt, auth, sid)
    branches = await rt.sessions.list_branches(auth, sid)
    by_id: dict[str, SessionNode] = {}
    for branch in branches:
        for node in await rt.sessions.get_active_path(auth, sid, branch.leaf_node_id):
            by_id[node.id] = node
    active = await rt.sessions.get_active_path(auth, sid)
    children: dict[str | None, list[SessionNode]] = {}
    for node in sorted(by_id.values(), key=lambda n: (n.created_at is None, n.created_at)):
        children.setdefault(node.parent_id, []).append(node)
    path = []
    for node in active:
        siblings = [s for s in children.get(node.parent_id, []) if s.node_type is node.node_type]
        item = node_json(node)
        item["siblings"] = [{"node_id": s.id, "branch_id": s.branch_id} for s in siblings]
        item["sibling_index"] = next((i for i, s in enumerate(siblings) if s.id == node.id), 0)
        path.append(item)
    return {
        "session": session_json(session),
        "branches": [branch_json(b) for b in branches],
        "active_path": path,
        "node_count": len(by_id),
        "completed_turn_ids": completed_turn_ids(by_id.values()),
    }


def completed_turn_ids(nodes: Iterable[SessionNode]) -> list[str]:
    """Turns whose terminal node is persisted (any branch): their SSE events are history."""
    done: set[str] = set()
    for node in nodes:
        p = node.payload
        turn_id = p.get("turn_id")
        if not isinstance(turn_id, str):
            continue
        terminal_assistant = node.node_type is NodeType.ASSISTANT and (
            p.get("final") or p.get("cancelled")
        )
        if terminal_assistant or node.node_type is NodeType.GUARDRAIL_BLOCKED:
            done.add(turn_id)
    return sorted(done)


async def _validate_attachments(
    rt: BffRuntime, auth: AuthContext, sid: str, ids: Sequence[str]
) -> tuple[str, ...]:
    seen: list[str] = []
    for aid in ids:
        ref = await rt.artifacts.get_ref(auth, aid)
        if ref.session_id != sid or ref.user_id != auth.user_id:
            raise ArtifactNotFoundError(aid)
        if aid not in seen:
            seen.append(aid)
    return tuple(seen)


async def _running_turns(state: BffState, auth: AuthContext) -> int:
    sessions = await state.rt.sessions.list_sessions(auth, limit=200)
    stored = sum(1 for s in sessions if s.status is TurnStatus.RUNNING)
    return max(stored, state.disp.active_turns(auth.user_id))


async def _ensure_can_start(state: BffState, auth: AuthContext, session: Session) -> None:
    if session.status is not TurnStatus.IDLE or state.disp.is_busy(session.id):
        raise ServiceError(
            409,
            "session already has an active turn; use the pending queue or cancel it first",
        )
    limit = state.settings.max_active_turns_per_user
    if await _running_turns(state, auth) >= limit:
        raise ServiceError(429, f"at most {limit} concurrent turns per user")


async def _dispatch(state: BffState, auth: AuthContext, request: TurnRequest) -> dict[str, Any]:
    turn_id = await state.disp.dispatch_turn(auth, request)
    return {
        "session_id": request.session_id,
        "turn_id": turn_id,
        "status": "accepted",
        "dispatch_mode": state.disp.mode,
        "stream_url": f"{API}/sessions/{request.session_id}/stream",
    }


async def _kick_queue(state: BffState, auth: AuthContext, sid: str) -> str | None:
    """Queued input on an idle session becomes the next turn right away."""
    session = await _owned_session(state.rt, auth, sid)
    if session.status is not TurnStatus.IDLE or state.disp.is_busy(sid):
        return None
    if await _running_turns(state, auth) >= state.settings.max_active_turns_per_user:
        return None
    turn_id = new_id()
    items = await take_leftover_pending(state.rt.queue, auth, sid, turn_id)
    if not items:
        return None
    content, attachments = merge_pending(items)
    await state.disp.dispatch_turn(
        auth, TurnRequest(sid, content, turn_id=turn_id, attachment_ids=attachments)
    )
    return turn_id


async def _upload_branch(state: BffState, auth: AuthContext, session: Session, notice: str) -> str:
    """Bind an upload to the active branch (anchoring an empty session first)."""
    rt = state.rt
    if session.active_leaf_id is not None:
        leaf = await rt.sessions.get_node(auth, session.id, session.active_leaf_id)
        if leaf.branch_id:
            return leaf.branch_id
    if session.status is not TurnStatus.IDLE or state.disp.is_busy(session.id):
        raise ServiceError(409, "the session is starting a turn; retry the upload in a moment")
    # The upload itself is user input: record it as the session's first user node so
    # the file is branch-scoped and visible on every branch derived from here.
    node = await rt.sessions.append_node(
        auth,
        SessionNode(
            session_id=session.id,
            node_type=NodeType.USER,
            payload={"text": notice, "upload_notice": True},
        ),
    )
    if node.branch_id is None:  # pragma: no cover - store contract
        raise ServiceError(500, "session store did not assign a branch")
    return node.branch_id


# =============================================================================== SSE


_END = object()


async def sse_events(
    rt: BffRuntime,
    auth: AuthContext,
    sid: str,
    last_event_id: str | None,
    *,
    heartbeat_seconds: float,
    close_on_done: bool = False,
    turn_id: str | None = None,
) -> AsyncIterator[str]:
    """Replay everything after ``last_event_id`` then follow the live stream."""
    queue: asyncio.Queue[Any] = asyncio.Queue(maxsize=2_000)

    async def pump() -> None:
        try:
            async for event in rt.bus.replay_and_stream(auth, sid, last_event_id):
                await queue.put(event)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # bus failure: tell the client to reconnect
            logger.warning("SSE pump for %s failed: %s", sid, exc)
        await queue.put(_END)

    task = asyncio.create_task(pump())
    try:
        yield "retry: 2000\n\n"
        while True:
            try:
                item = await asyncio.wait_for(queue.get(), timeout=heartbeat_seconds)
            except TimeoutError:
                yield ": keep-alive\n\n"
                continue
            if item is _END:
                return
            event: StreamEvent = item
            yield sse_frame(event)
            terminal = event.event_type in (StreamEventType.DONE, StreamEventType.ERROR)
            if (
                close_on_done
                and terminal
                and (turn_id is None or event.turn_id == turn_id)
                and (event.payload or {}).get("outcome") != "waiting_hitl"
            ):
                return
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await task


# =============================================================================== phase 2 always-on
#
# Phase 2 Always-On endpoints (spec §21.2 / §21.5). In ``http`` dispatch mode the BFF is a
# thin authenticated proxy to the Main Agent Service: the caller's own ``Authorization`` /
# ``X-SSO-Token`` header is forwarded so the Main Agent re-derives identity itself. In the
# ``inprocess`` demo mode the same JSON contract is served from in-memory harness stores.
# Request bodies are parsed with ``extra="ignore"`` models: a forged ``user_id`` is dropped
# before anything is forwarded or stored.

PHASE2_FORWARD_HEADERS = ("authorization", "x-sso-token", "x-request-id")
DEFAULT_TOKEN_CIPHER_SECRET = "enterprise-chat-dev-aes256-gcm-key-v1"


class TimerBody(_Body):
    kind: str = Field(default="cron", max_length=32)
    name: str = Field(min_length=1, max_length=200)
    prompt: str = Field(min_length=1, max_length=4_000)
    cron_expr: str | None = Field(default=None, max_length=128)
    delay_seconds: int | None = Field(default=None, ge=0, le=MAX_FOLLOWUP_DELAY_SECONDS)
    session_policy: str | None = Field(default=None, max_length=32)
    session_id: str | None = Field(default=None, max_length=128)
    fire_immediately: bool = False


def _validate_cron_gaps(cron_expr: str, first_run: datetime) -> None:
    """Every gap across the first ``CRON_GAP_SAMPLE_FIRINGS`` runs must be >= 300s."""
    prev = first_run
    for _ in range(CRON_GAP_SAMPLE_FIRINGS - 1):
        nxt = compute_next_cron_run(cron_expr, base=prev)
        if (nxt - prev).total_seconds() < DEFAULT_MIN_CRON_INTERVAL_SECONDS:
            raise ValidationError(
                f"cron interval must be at least {DEFAULT_MIN_CRON_INTERVAL_SECONDS} seconds "
                f"between every run (runs at {prev.isoformat()} and {nxt.isoformat()})"
            )
        prev = nxt


class InboxBody(_Body):
    source: str = Field(default="webhook", min_length=1, max_length=32)
    external_event_id: str = Field(min_length=1, max_length=256)
    session_id: str | None = Field(default=None, max_length=128)
    run_mode: str = Field(default="background", max_length=32)
    payload: dict[str, Any] = Field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class Phase2Response:
    status_code: int
    body: Any


class Phase2Gateway(Protocol):
    """Backend of the ``/api/v1/timers|inbox|notifications`` endpoints."""

    mode: str

    async def forward(
        self,
        principal: Principal,
        method: str,
        path: str,
        *,
        headers: Mapping[str, str],
        json_body: Mapping[str, Any] | None = None,
        params: Mapping[str, Any] | None = None,
    ) -> Phase2Response: ...

    async def aclose(self) -> None: ...


def _forward_headers(principal: Principal, headers: Mapping[str, str]) -> dict[str, str]:
    """Copy only the caller's credential / tracing headers (never cookies or hop headers)."""
    out = {
        name: value
        for name, value in ((k.lower(), v) for k, v in headers.items())
        if name in PHASE2_FORWARD_HEADERS and value
    }
    if "authorization" not in out and "x-sso-token" not in out:
        out["authorization"] = f"Bearer {principal.auth.sso_token}"
    if "x-request-id" not in out and principal.auth.request_id:
        out["x-request-id"] = principal.auth.request_id
    return out


class HttpPhase2Gateway:
    """Proxy Phase 2 calls to the Main Agent Service as the end user."""

    mode = "http"

    def __init__(
        self,
        base_url: str,
        *,
        client: httpx.AsyncClient | None = None,
        timeout_seconds: float = 10.0,
    ) -> None:
        if not base_url:
            raise ValueError("MAIN_AGENT_URL is required for the http Phase 2 proxy")
        self._base = base_url.rstrip("/")
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(timeout=timeout_seconds)

    async def forward(
        self,
        principal: Principal,
        method: str,
        path: str,
        *,
        headers: Mapping[str, str],
        json_body: Mapping[str, Any] | None = None,
        params: Mapping[str, Any] | None = None,
    ) -> Phase2Response:
        try:
            response = await self._client.request(
                method,
                f"{self._base}{API}{path}",
                json=dict(json_body) if json_body is not None else None,
                params=dict(params or {}),
                headers=_forward_headers(principal, headers),
            )
        except httpx.HTTPError as exc:
            raise DispatchError(f"main agent unreachable: {type(exc).__name__}") from exc
        if response.status_code >= 500:
            raise DispatchError(f"main agent returned HTTP {response.status_code}")
        try:
            body = response.json()
        except ValueError:
            body = {"detail": f"main agent returned HTTP {response.status_code}"}
        return Phase2Response(response.status_code, body)

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()


def phase2_timer_json(t: TimerSpec) -> dict[str, Any]:
    """Same wire shape as the Main Agent's ``/api/v1/timers`` (never exposes ciphertext)."""
    return {
        "id": t.id,
        "kind": t.kind.value,
        "name": t.name,
        "prompt": t.prompt,
        "cron_expr": t.cron_expr,
        "session_policy": t.effective_session_policy.value,
        "session_id": t.session_id,
        "status": t.status.value,
        "next_run_at": t.next_run_at.isoformat(),
        "last_run_at": t.last_run_at.isoformat() if t.last_run_at else None,
        "has_encrypted_token": t.encrypted_token is not None,
        "created_at": t.created_at.isoformat(),
    }


def phase2_notification_json(n: OutboxNotification) -> dict[str, Any]:
    return {
        "id": n.id,
        "session_id": n.session_id,
        "timer_id": n.timer_id,
        "title": n.title,
        "body": n.body,
        "priority": n.priority,
        "status": n.status.value,
        "created_at": n.created_at.isoformat(),
    }


_SEGMENT_RE = re.compile(r"^[A-Za-z0-9._~-]{1,128}$")


def _seg(value: str) -> str:
    """Validate a path id before it is interpolated into an upstream URL (no ``/``, ``..``)."""
    if not _SEGMENT_RE.fullmatch(value) or value in (".", ".."):
        raise NotFoundError(value)
    return value


def _flag(params: Mapping[str, Any] | None, name: str) -> bool:
    raw = (params or {}).get(name, False)
    if isinstance(raw, bool):
        return raw
    return str(raw).strip().lower() in ("1", "true", "yes", "on")


class LocalPhase2Gateway:
    """In-process demo backend: harness in-memory Inbox / Timer / Outbox stores.

    ``tick`` drives an :class:`AlwaysOnWorker` on the in-process demo orchestrator when one
    is available (otherwise ``503``). Stored SSO tokens are AES-256-GCM encrypted.
    """

    mode = "inprocess"

    def __init__(
        self,
        *,
        verifier: TokenVerifier,
        sessions: Any | None = None,
        orchestrator: Any | None = None,
        permissions: Any | None = None,
        cipher: AesGcmTokenCipher | None = None,
    ) -> None:
        self.cipher = cipher or AesGcmTokenCipher.from_secret(
            os.environ.get("TOKEN_CIPHER_KEY", DEFAULT_TOKEN_CIPHER_SECRET)
        )
        self.inbox = InMemoryEventInboxAdapter()
        self.timers = InMemoryTimerStoreAdapter(cipher=self.cipher)
        self.outbox = InMemoryOutboxAdapter()
        self.worker: AlwaysOnWorker | None = None
        if sessions is not None and orchestrator is not None:

            async def _verify(_timer: TimerSpec, token: str) -> AuthContext:
                principal = await verifier.verify(token)
                if not isinstance(principal, Principal):
                    raise AuthenticationError("token verifier returned an invalid principal")
                return principal.auth

            self.worker = AlwaysOnWorker(
                inbox=self.inbox,
                timers=self.timers,
                sessions=sessions,
                orchestrator=orchestrator,
                cipher=self.cipher,
                permissions=permissions,
                auth_verifier=_verify,
            )

    async def forward(
        self,
        principal: Principal,
        method: str,
        path: str,
        *,
        headers: Mapping[str, str],
        json_body: Mapping[str, Any] | None = None,
        params: Mapping[str, Any] | None = None,
    ) -> Phase2Response:
        auth = principal.auth
        body = dict(json_body or {})
        try:
            match method.upper(), path.strip("/").split("/"):
                case "POST", ["timers"]:
                    return Phase2Response(201, await self._create_timer(auth, body))
                case "GET", ["timers"]:
                    rows = await self.timers.list_timers(
                        auth, active_only=_flag(params, "active_only")
                    )
                    return Phase2Response(200, {"timers": [phase2_timer_json(t) for t in rows]})
                case "POST", ["timers", "refresh-token"]:
                    n = await self.timers.refresh_user_tokens(auth, resume_reauth_paused=True)
                    return Phase2Response(200, {"refreshed": n})
                case "POST", ["timers", "tick"]:
                    return await self._tick(auth)
                case "POST", ["timers", timer_id, ("pause" | "resume") as action]:
                    target = TimerStatus.PAUSED if action == "pause" else TimerStatus.ACTIVE
                    updated = await self.timers.update_status(auth, timer_id, target)
                    return Phase2Response(200, phase2_timer_json(updated))
                case "DELETE", ["timers", timer_id]:
                    if not await self.timers.delete(auth, timer_id):
                        return Phase2Response(404, {"detail": "timer not found"})
                    return Phase2Response(200, {"deleted": True, "id": timer_id})
                case "POST", ["inbox"]:
                    return Phase2Response(202, await self._enqueue(auth, body))
                case "GET", ["notifications"]:
                    rows = await self.outbox.list_notifications(
                        auth, unread_only=_flag(params, "unread_only")
                    )
                    return Phase2Response(
                        200, {"notifications": [phase2_notification_json(n) for n in rows]}
                    )
                case "POST", ["notifications", notification_id, "read"]:
                    marked = await self.outbox.mark_delivered(auth, [notification_id])
                    return Phase2Response(200, {"marked": marked})
        except NotFoundError as exc:
            return Phase2Response(404, {"detail": str(exc) or "not found"})
        except (ValidationError, ValueError) as exc:
            return Phase2Response(400, {"detail": str(exc) or "invalid request"})
        return Phase2Response(404, {"detail": "not found"})

    async def _create_timer(self, auth: AuthContext, body: Mapping[str, Any]) -> dict[str, Any]:
        req = TimerBody.model_validate(body)
        active = await self.timers.list_timers(auth, active_only=True)
        if len(active) >= DEFAULT_MAX_ACTIVE_TIMERS:
            raise ValidationError(
                f"active timer quota exceeded ({DEFAULT_MAX_ACTIVE_TIMERS} active timers max)"
            )
        kind = TimerKind(req.kind)
        now = utcnow()
        if kind is TimerKind.CRON:
            if not req.cron_expr:
                raise ValidationError("cron_expr is required for cron timers")
            first_run = compute_next_cron_run(req.cron_expr, base=now)
            _validate_cron_gaps(req.cron_expr, first_run)
            next_run = now - timedelta(seconds=1) if req.fire_immediately else first_run
        else:
            delay = req.delay_seconds if req.delay_seconds is not None else 60
            next_run = (
                now - timedelta(seconds=1)
                if req.fire_immediately
                else now + timedelta(seconds=delay)
            )
        spec = TimerSpec(
            id=new_id(),
            user_id=auth.user_id,  # identity only ever from the verified token
            kind=kind,
            name=req.name,
            prompt=req.prompt,
            cron_expr=req.cron_expr,
            session_policy=SessionPolicy(req.session_policy) if req.session_policy else None,
            session_id=req.session_id,
            next_run_at=next_run,
        )
        return phase2_timer_json(await self.timers.create(auth, spec))

    async def _enqueue(self, auth: AuthContext, body: Mapping[str, Any]) -> dict[str, Any]:
        req = InboxBody.model_validate(body)
        event = InboxEvent(
            id=new_id(),
            user_id=auth.user_id,
            session_id=req.session_id,
            source=req.source,
            external_event_id=req.external_event_id,
            run_mode=RunMode(req.run_mode),
            payload=req.payload,
        )
        saved, inserted = await self.inbox.enqueue(auth, event)
        return {"event_id": saved.id, "status": saved.status.value, "deduplicated": not inserted}

    async def _tick(self, auth: AuthContext) -> Phase2Response:
        if self.worker is None:
            return Phase2Response(503, {"detail": "background runs are unavailable"})
        summary = await self.worker.tick(user_id=auth.user_id)
        return Phase2Response(
            200,
            {
                "due_timers": summary.due_timers,
                "enqueued_events": summary.enqueued_events,
                "executed_runs": summary.executed_runs,
                "reauth_paused": summary.reauth_paused,
                "errors": summary.errors,
            },
        )

    async def aclose(self) -> None:
        return None


# =============================================================================== app factory


def create_app(
    settings: BffSettings | None = None,
    *,
    runtime: BffRuntime | None = None,
    dispatcher: TurnDispatcher | None = None,
    verifier: TokenVerifier | None = None,
    orchestrator_factory: OrchestratorFactory | None = None,
    phase2_gateway: Phase2Gateway | None = None,
) -> FastAPI:
    settings = settings or BffSettings.from_env()
    if verifier is None:
        if not settings.allow_demo_tokens:
            raise RuntimeError("no TokenVerifier configured and demo tokens are disabled")
        verifier = DemoTokenVerifier()
    token_verifier: TokenVerifier = verifier
    local_orchestrator: list[Any] = []  # set when the in-process demo agent is built

    def make_dispatcher(rt: BffRuntime) -> TurnDispatcher:
        if settings.dispatch_mode == "http":
            return HttpMainAgentDispatcher(
                settings.main_agent_url, timeout_seconds=settings.dispatch_timeout_seconds
            )
        if orchestrator_factory is not None:
            orchestrator = orchestrator_factory(rt, settings)
        else:
            from backend_bff.demo_agent import build_demo_orchestrator

            orchestrator = build_demo_orchestrator(rt, settings)
        local_orchestrator[:] = [orchestrator]
        return InProcessMainAgentDispatcher(
            orchestrator, sessions=rt.sessions, queue=rt.queue, bus=rt.bus
        )

    def make_phase2() -> Phase2Gateway:
        if settings.dispatch_mode == "http":
            return HttpPhase2Gateway(
                settings.main_agent_url, timeout_seconds=settings.dispatch_timeout_seconds
            )
        rt = state.rt
        return LocalPhase2Gateway(
            verifier=token_verifier,
            sessions=rt.sessions,
            orchestrator=local_orchestrator[0] if local_orchestrator else None,
            permissions=rt.permissions,
        )

    if runtime is None and settings.storage == "memory":
        runtime = build_memory_runtime(settings)
    state = BffState(
        settings=settings,
        authenticator=Authenticator(verifier, runtime.permissions if runtime else None),
        runtime=runtime,
        dispatcher=dispatcher,
        verifier=verifier,
        phase2=phase2_gateway,
        phase2_factory=make_phase2,
    )
    if runtime is not None and dispatcher is None:
        state.dispatcher = make_dispatcher(runtime)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        if state.runtime is None:  # pragma: no cover - needs PostgreSQL / Redis / MinIO
            state.runtime = await build_postgres_runtime(settings)
            state.authenticator = Authenticator(verifier, state.runtime.permissions)
            state.dispatcher = state.dispatcher or make_dispatcher(state.runtime)
        try:
            yield
        finally:
            for label, resource in (
                ("phase2", state.phase2),
                ("dispatcher", state.dispatcher),
                ("runtime", state.runtime),
            ):
                if resource is not None:
                    try:
                        await resource.aclose()
                    except Exception:
                        logger.exception("backend-bff %s shutdown failed", label)

    app = FastAPI(
        title="Enterprise Agent Platform — Backend BFF",
        version=__version__,
        lifespan=lifespan,
    )
    app.state.bff = state
    _install_error_handlers(app)
    _install_routes(app)
    if settings.serve_ui and STATIC_DIR.is_dir():
        app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

        @app.get("/", include_in_schema=False)
        async def index() -> FileResponse:
            return FileResponse(STATIC_DIR / "index.html", headers={"Cache-Control": "no-cache"})

    return app


def _install_error_handlers(app: FastAPI) -> None:
    def problem(status: int, detail: str, headers: Mapping[str, str] | None = None) -> JSONResponse:
        return JSONResponse({"detail": detail}, status_code=status, headers=dict(headers or {}))

    @app.exception_handler(ServiceError)
    async def _service(_: Request, exc: ServiceError) -> JSONResponse:
        return problem(exc.status_code, exc.detail)

    @app.exception_handler(AuthenticationError)
    async def _auth(_: Request, exc: AuthenticationError) -> JSONResponse:
        return problem(401, "authentication required", {"WWW-Authenticate": "Bearer"})

    @app.exception_handler(NotFoundError)
    async def _nf(_: Request, exc: NotFoundError) -> JSONResponse:
        return problem(404, "not found")

    @app.exception_handler(InvalidStateTransitionError)
    async def _state_err(_: Request, exc: InvalidStateTransitionError) -> JSONResponse:
        return problem(409, str(exc) or "invalid state transition")

    @app.exception_handler(ConcurrencyConflictError)
    async def _conflict(_: Request, exc: ConcurrencyConflictError) -> JSONResponse:
        return problem(409, str(exc) or "conflict")

    @app.exception_handler(ValidationError)
    async def _validation(_: Request, exc: ValidationError) -> JSONResponse:
        return problem(422, str(exc) or "invalid request")

    @app.exception_handler(DispatchError)
    async def _dispatch_err(_: Request, exc: DispatchError) -> JSONResponse:
        return problem(502, str(exc))

    @app.exception_handler(HarnessError)
    async def _harness(_: Request, exc: HarnessError) -> JSONResponse:
        name = type(exc).__name__
        if name == "PermissionDeniedError":
            return problem(403, "forbidden")
        logger.warning("unmapped harness error %s: %s", name, exc)
        return problem(400, "request could not be processed")

    @app.exception_handler(RequestValidationError)
    async def _req_validation(_: Request, exc: RequestValidationError) -> JSONResponse:
        errors = [
            {"loc": list(e.get("loc", ())), "msg": e.get("msg", "")} for e in exc.errors()[:10]
        ]
        return JSONResponse({"detail": "invalid request", "errors": errors}, status_code=422)


def _install_routes(app: FastAPI) -> None:
    # ------------------------------------------------------------------ health & identity
    @app.get("/health")
    async def health(state: State) -> dict[str, Any]:
        return {
            "status": "ok",
            "version": __version__,
            "dispatch_mode": state.dispatcher.mode if state.dispatcher else "starting",
            "storage": state.settings.storage,
        }

    @app.get(f"{API}/me")
    async def me(principal: CurrentPrincipal, state: State) -> dict[str, Any]:
        caps = principal.auth.capabilities
        return {
            "user_id": principal.user_id,
            "display_name": principal.display_name,
            "department": principal.department,
            "roles": list(principal.roles),
            "persona": principal.persona,
            "persona_title": principal.title,
            "capabilities": {
                "domain_agents": [
                    {"name": a.name, "description": a.description}
                    for a in sorted(caps.domain_agents, key=lambda a: a.name)
                ],
                "skills": sorted(caps.skills),
                "mcp_tools": sorted(caps.mcp_tools),
                "scopes": sorted(caps.scopes),
            },
            "limits": {
                "max_active_turns": state.settings.max_active_turns_per_user,
                "max_upload_bytes": state.settings.max_upload_bytes,
            },
            "dispatch_mode": state.disp.mode,
        }

    # ------------------------------------------------------------------ sessions
    @app.post(f"{API}/sessions", status_code=201)
    async def create_session(
        principal: CurrentPrincipal, state: State, body: CreateSessionBody | None = None
    ) -> dict[str, Any]:
        title = (body.title if body and body.title else "New Chat").strip() or "New Chat"
        session = await state.rt.sessions.create_session(principal.auth, title=title)
        return session_json(session)

    @app.get(f"{API}/sessions")
    async def list_sessions(
        principal: CurrentPrincipal,
        state: State,
        limit: Annotated[int, Query(ge=1, le=100)] = 50,
        offset: Annotated[int, Query(ge=0, le=10_000)] = 0,
    ) -> dict[str, Any]:
        sessions = await state.rt.sessions.list_sessions(principal.auth, limit=limit, offset=offset)
        return {"sessions": [session_json(s, busy=state.disp.is_busy(s.id)) for s in sessions]}

    @app.get(f"{API}/sessions/{{sid}}")
    async def get_session(sid: str, principal: CurrentPrincipal, state: State) -> dict[str, Any]:
        session = await _owned_session(state.rt, principal.auth, sid)
        branches = await state.rt.sessions.list_branches(principal.auth, sid)
        return {
            **session_json(session, busy=state.disp.is_busy(sid)),
            "branches": [branch_json(b) for b in branches],
        }

    @app.get(f"{API}/sessions/{{sid}}/nodes")
    async def get_nodes(sid: str, principal: CurrentPrincipal, state: State) -> dict[str, Any]:
        tree = await load_tree(state.rt, principal.auth, sid)
        tree["session"]["is_running"] = tree["session"]["is_running"] or state.disp.is_busy(sid)
        return tree

    app.add_api_route(f"{API}/sessions/{{sid}}/tree", get_nodes, methods=["GET"])

    # ------------------------------------------------------------------ turns
    @app.post(f"{API}/sessions/{{sid}}/messages", status_code=202)
    async def post_message(
        sid: str, body: MessageBody, principal: CurrentPrincipal, state: State
    ) -> dict[str, Any]:
        auth = principal.auth
        session = await _owned_session(state.rt, auth, sid)
        attachments = await _validate_attachments(state.rt, auth, sid, body.attachment_ids)
        await _ensure_can_start(state, auth, session)
        return await _dispatch(
            state,
            auth,
            TurnRequest(
                sid,
                body.content,
                attachment_ids=attachments,
                client_options=body.client_options,
            ),
        )

    app.add_api_route(
        f"{API}/sessions/{{sid}}/turns", post_message, methods=["POST"], status_code=202
    )

    @app.post(f"{API}/sessions/{{sid}}/edit", status_code=202)
    async def edit_message(
        sid: str, body: EditBody, principal: CurrentPrincipal, state: State
    ) -> dict[str, Any]:
        auth = principal.auth
        rt = state.rt
        session = await _owned_session(rt, auth, sid)
        fork_from_root = False
        if body.node_id:
            edited = await rt.sessions.get_node(auth, sid, body.node_id)
            if edited.node_type is not NodeType.USER:
                raise ServiceError(422, "only user messages can be edited")
            parent_id = edited.parent_id
            # editing the first message: fork a new root (parent_id=None) on a fresh branch
            fork_from_root = parent_id is None
        elif body.parent_node_id:
            parent_id = (await rt.sessions.get_node(auth, sid, body.parent_node_id)).id
        else:
            raise ServiceError(422, "node_id or parent_node_id is required")
        attachments = await _validate_attachments(rt, auth, sid, body.attachment_ids)
        await _ensure_can_start(state, auth, session)
        result = await _dispatch(
            state,
            auth,
            TurnRequest(
                sid,
                body.content,
                parent_node_id=parent_id,
                fork_from_root=fork_from_root,
                attachment_ids=attachments,
                client_options=body.client_options,
            ),
        )
        result["parent_node_id"] = parent_id
        result["fork_from_root"] = fork_from_root
        return result

    @app.post(f"{API}/sessions/{{sid}}/branches/{{branch_id}}/switch")
    async def switch_branch(
        sid: str, branch_id: str, principal: CurrentPrincipal, state: State
    ) -> dict[str, Any]:
        auth = principal.auth
        session = await _owned_session(state.rt, auth, sid)
        if session.status is not TurnStatus.IDLE or state.disp.is_busy(sid):
            raise ServiceError(
                409,
                f"cannot switch branches while the session is {session.status.value}; "
                "finish or cancel the active turn first",
            )
        branches = await state.rt.sessions.list_branches(auth, sid)
        branch = next((b for b in branches if b.branch_id == branch_id), None)
        if branch is None:
            raise NodeNotFoundError(branch_id)
        await state.rt.sessions.move_leaf(auth, sid, branch.leaf_node_id)
        return await load_tree(state.rt, auth, sid)

    @app.post(f"{API}/sessions/{{sid}}/cancel", status_code=202)
    async def cancel_turn(sid: str, principal: CurrentPrincipal, state: State) -> dict[str, Any]:
        auth = principal.auth
        session = await _owned_session(state.rt, auth, sid)
        busy = state.disp.is_busy(sid)
        waiting = session.status is TurnStatus.WAITING_HITL
        active = session.status is TurnStatus.RUNNING or waiting or busy
        if active:
            await state.rt.queue.cancel_turn(auth, sid, session.active_turn_id)
        if waiting and not busy and session.active_turn_id:
            # a parked HITL turn has no live loop listening for the control signal:
            # resume it with an explicit cancel so it closes out as cancelled
            await state.disp.dispatch_hitl(auth, sid, session.active_turn_id, "", decision="cancel")
        return {"session_id": sid, "turn_id": session.active_turn_id, "signalled": active}

    @app.post(f"{API}/sessions/{{sid}}/hitl/{{request_id}}", status_code=202)
    async def submit_hitl(
        sid: str, request_id: str, body: HitlBody, principal: CurrentPrincipal, state: State
    ) -> dict[str, Any]:
        auth = principal.auth
        answer = (body.answer or body.choice or "").strip()
        if not answer and body.decision is None:
            raise ServiceError(422, "answer is required")
        session = await _owned_session(state.rt, auth, sid)
        if session.status is not TurnStatus.WAITING_HITL or session.active_turn_id != request_id:
            raise ServiceError(409, "this turn is not waiting for user input")
        await state.disp.dispatch_hitl(auth, sid, request_id, answer, decision=body.decision)
        return {"session_id": sid, "turn_id": request_id, "status": "accepted"}

    # ------------------------------------------------------------------ SSE
    @app.get(f"{API}/sessions/{{sid}}/stream")
    async def stream(
        sid: str,
        request: Request,
        principal: StreamPrincipal,
        state: State,
        last_event_id: Annotated[str | None, Query(max_length=41)] = None,
        close_on_done: bool = False,
        turn_id: Annotated[str | None, Query(max_length=64)] = None,
    ) -> StreamingResponse:
        auth = principal.auth
        await _owned_session(state.rt, auth, sid)  # defence line 5: verify before streaming
        cursor = request.headers.get("last-event-id") or last_event_id
        if cursor is not None and not _EVENT_ID_RE.fullmatch(cursor):
            raise ServiceError(400, "invalid Last-Event-ID")
        return StreamingResponse(
            sse_events(
                state.rt,
                auth,
                sid,
                cursor,
                heartbeat_seconds=state.settings.sse_heartbeat_seconds,
                close_on_done=close_on_done,
                turn_id=turn_id,
            ),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache, no-transform",
                "X-Accel-Buffering": "no",
                "Connection": "keep-alive",
            },
        )

    # ------------------------------------------------------------------ pending queue
    @app.post(f"{API}/sessions/{{sid}}/queue", status_code=201)
    async def enqueue(
        sid: str, body: QueueBody, principal: CurrentPrincipal, state: State
    ) -> dict[str, Any]:
        auth = principal.auth
        await _owned_session(state.rt, auth, sid)
        attachments = await _validate_attachments(state.rt, auth, sid, body.attachment_ids)
        item = await state.rt.queue.enqueue(
            auth, sid, body.content, injection_mode=body.injection_mode, attachment_ids=attachments
        )
        dispatched = await _kick_queue(state, auth, sid)
        return {"item": pending_json(item), "dispatched_turn_id": dispatched}

    @app.get(f"{API}/sessions/{{sid}}/queue")
    async def list_queue(
        sid: str,
        principal: CurrentPrincipal,
        state: State,
        status: Annotated[str, Query(pattern="^(queued|consumed|cancelled|all)$")] = "queued",
    ) -> dict[str, Any]:
        auth = principal.auth
        await _owned_session(state.rt, auth, sid)
        wanted = None if status == "all" else PendingStatus(status)
        items = await state.rt.pending.list_pending(auth, sid, status=wanted)
        return {"items": [pending_json(i) for i in items]}

    @app.patch(f"{API}/sessions/{{sid}}/queue/{{qid}}")
    async def edit_queue(
        sid: str, qid: str, body: QueuePatchBody, principal: CurrentPrincipal, state: State
    ) -> dict[str, Any]:
        auth = principal.auth
        await _owned_session(state.rt, auth, sid)
        if body.content is None and body.injection_mode is None and not body.force_steer:
            raise ServiceError(422, "nothing to update")
        queue = state.rt.queue
        steer = body.force_steer or body.injection_mode is InjectionMode.FORCE_STEER
        mode = None if steer else body.injection_mode
        item = None
        if body.content is not None or mode is not None:
            item = await queue.edit(auth, sid, qid, content=body.content, injection_mode=mode)
        if steer:
            item = await queue.force_steer(auth, sid, qid)
        assert item is not None
        dispatched = await _kick_queue(state, auth, sid)
        return {"item": pending_json(item), "dispatched_turn_id": dispatched}

    @app.post(f"{API}/sessions/{{sid}}/queue/{{qid}}/steer")
    async def steer_queue(
        sid: str, qid: str, principal: CurrentPrincipal, state: State
    ) -> dict[str, Any]:
        auth = principal.auth
        await _owned_session(state.rt, auth, sid)
        item = await state.rt.queue.force_steer(auth, sid, qid)
        dispatched = await _kick_queue(state, auth, sid)
        return {"item": pending_json(item), "dispatched_turn_id": dispatched}

    @app.delete(f"{API}/sessions/{{sid}}/queue/{{qid}}")
    async def delete_queue(
        sid: str, qid: str, principal: CurrentPrincipal, state: State
    ) -> dict[str, Any]:
        auth = principal.auth
        await _owned_session(state.rt, auth, sid)
        item = await state.rt.queue.delete(auth, sid, qid)
        return {"item": pending_json(item)}

    # ------------------------------------------------------------------ uploads
    @app.post(f"{API}/sessions/{{sid}}/uploads", status_code=201)
    async def upload(
        sid: str,
        principal: CurrentPrincipal,
        state: State,
        file: Annotated[UploadFile, File()],
    ) -> Response:
        auth = principal.auth
        rt = state.rt
        session = await _owned_session(rt, auth, sid)
        filename = safe_filename(normalize_unicode_filename(file.filename or "upload"))
        ext = ("." + filename.rsplit(".", 1)[-1].lower()) if "." in filename else ""
        fast = rt.ingestion if isinstance(rt.ingestion, FastUploadIngestionAdapter) else None
        route = "direct"
        if fast is None:  # legacy extension routing for the async mock Docling adapter
            if ext in INSTANT_EXTENSIONS:
                route = "direct"
            elif ext in DOCLING_EXTENSIONS:
                route = "docling"
            else:
                raise ServiceError(415, f"unsupported file type '{ext or filename}'")
        limit = state.settings.max_upload_bytes
        data = await file.read(limit + 1)
        if len(data) > limit:
            raise ServiceError(413, f"file exceeds {limit} bytes")
        if not data:
            raise ServiceError(422, "file is empty")

        upload_id = new_id()
        virtual_path = f"/uploads/{upload_id}/{filename}"
        if fast is not None:
            # Step 0 + the four lanes run BEFORE anything is stored or anchored.
            try:
                analysis = await fast.analyze(data, filename)
            except UploadTooLargeError as exc:
                raise ServiceError(413, str(exc)) from exc
            except UnsupportedMediaError as exc:
                raise ServiceError(415, str(exc)) from exc
            except ValidationError as exc:
                raise ServiceError(400, str(exc)) from exc
            branch_id = await _upload_branch(
                state, auth, session, f"[Uploaded file: {virtual_path}]"
            )
            summary = await fast.store_analysis(auth, sid, branch_id, virtual_path, data, analysis)
            ref = summary.artifact
            fast_body: dict[str, Any] = {
                "upload_id": upload_id,
                "route": route,
                "artifact": artifact_json(ref),
                "artifact_id": ref.artifact_id,
                "virtual_path": ref.virtual_path,
                "output_folder": f"/uploads/{ref.artifact_id}/",
                "outputs": [artifact_json(o) for o in summary.outputs],
                **summary.to_json(),
            }
            return JSONResponse(fast_body, status_code=201)

        branch_id = await _upload_branch(state, auth, session, f"[Uploaded file: {virtual_path}]")
        content_type = guess_content_type(filename)
        ref = await rt.artifacts.put_bytes(auth, sid, branch_id, virtual_path, data, content_type)
        body: dict[str, Any] = {
            "upload_id": upload_id,
            "route": route,
            "artifact": artifact_json(ref),
            "artifact_id": ref.artifact_id,
            "virtual_path": ref.virtual_path,
            "status": AttachmentStatus.READY.value,
        }
        if route == "docling":
            ticket = await rt.artifacts.issue_scoped_read_url(auth, ref.artifact_id)
            await rt.ingestion.submit(
                auth,
                IngestionJob(
                    job_id=new_id(),
                    artifact_id=ref.artifact_id,
                    session_id=sid,
                    branch_id=branch_id,
                    source_ticket=ticket,
                ),
            )
            ref = await rt.artifacts.get_ref(auth, ref.artifact_id)
            body["artifact"] = artifact_json(ref)
            body["status"] = ref.ingest_status.value
            body["output_folder"] = f"/uploads/{ref.artifact_id}/"
            body["index_path"] = f"/uploads/{ref.artifact_id}/index.md"
            return JSONResponse(body, status_code=202)
        return JSONResponse(body, status_code=201)

    @app.get(f"{API}/sessions/{{sid}}/uploads/{{aid}}")
    async def upload_status(
        sid: str, aid: str, principal: CurrentPrincipal, state: State
    ) -> dict[str, Any]:
        auth = principal.auth
        await _owned_session(state.rt, auth, sid)
        ref = await state.rt.artifacts.get_ref(auth, aid)
        if ref.session_id != sid:
            raise ArtifactNotFoundError(aid)
        outputs = await state.rt.artifacts.list_visible(
            auth, sid, [ref.branch_id], prefix=f"/uploads/{aid}"
        )
        meta = await load_upload_meta(state.rt.artifacts, auth, ref)
        return {
            "artifact": artifact_json(ref),
            "status": ref.ingest_status.value,
            "outputs": [artifact_json(o) for o in outputs],
            "lane": meta.get("lane") if meta else None,
            "meta": meta,
        }

    # ------------------------------------------------------------------ artifacts
    @app.get(f"{API}/sessions/{{sid}}/artifacts")
    async def list_artifacts(
        sid: str,
        principal: CurrentPrincipal,
        state: State,
        scope: Annotated[str, Query(pattern="^(active|all)$")] = "active",
        include_derived: bool = False,
    ) -> dict[str, Any]:
        auth = principal.auth
        rt = state.rt
        await _owned_session(rt, auth, sid)
        if scope == "all":
            branch_ids = [b.branch_id for b in await rt.sessions.list_branches(auth, sid)]
        else:
            path = await rt.sessions.get_active_path(auth, sid)
            branch_ids = sorted({n.branch_id for n in path if n.branch_id})
        refs = await rt.artifacts.list_visible(auth, sid, branch_ids) if branch_ids else []
        refs = [r for r in refs if r.user_id == auth.user_id and r.session_id == sid]
        if not include_derived:  # hide upload lane outputs (meta / profile / display …)
            ids = {r.artifact_id for r in refs}
            refs = [r for r in refs if not is_derived_upload_output(r, ids)]
        return {"artifacts": [artifact_json(r) for r in refs], "branch_ids": branch_ids}

    @app.get(f"{API}/sessions/{{sid}}/artifacts/{{aid}}")
    async def get_artifact(
        sid: str,
        aid: str,
        principal: CurrentPrincipal,
        state: State,
        download: bool = False,
        inline: bool = False,
    ) -> Response:
        auth = principal.auth
        rt = state.rt
        await _owned_session(rt, auth, sid)
        ref = await rt.artifacts.get_ref(auth, aid)
        if ref.session_id != sid or ref.user_id != auth.user_id:
            raise ArtifactNotFoundError(aid)
        if download or inline:
            data = await rt.artifacts.get_bytes(auth, aid)
            return _content_response(ref, data, inline=inline)
        body = artifact_json(ref)
        ext = "." + ref.virtual_path.rsplit(".", 1)[-1].lower() if "." in ref.virtual_path else ""
        is_text = ref.content_type.startswith("text/") or ext in TEXT_EXTENSIONS
        if is_text and ref.size_bytes <= MAX_PREVIEW_BYTES:
            raw = await rt.artifacts.get_bytes(auth, aid)
            body["preview"] = raw.decode("utf-8", "replace")
        return JSONResponse(body)

    @app.get(f"{API}/sessions/{{sid}}/artifacts/{{aid}}/content")
    async def artifact_content(
        sid: str,
        aid: str,
        principal: CurrentPrincipal,
        state: State,
        inline: bool = True,
    ) -> Response:
        """Raw bytes for ``<img loading="lazy">`` (authenticated + tenant-checked)."""
        auth = principal.auth
        rt = state.rt
        await _owned_session(rt, auth, sid)
        ref = await rt.artifacts.get_ref(auth, aid)
        if ref.session_id != sid or ref.user_id != auth.user_id:
            raise ArtifactNotFoundError(aid)
        return _content_response(ref, await rt.artifacts.get_bytes(auth, aid), inline=inline)

    @app.get(f"{API}/artifacts/{{aid}}/download")
    async def download_artifact(
        aid: str,
        principal: CurrentPrincipal,
        state: State,
        inline: bool = False,
    ) -> Response:
        """Session-independent authenticated artifact download / inline image preview (spec §10.3)."""
        auth = principal.auth
        rt = state.rt
        ref = await rt.artifacts.get_ref(auth, aid)
        if ref.user_id != auth.user_id:
            raise ArtifactNotFoundError(aid)
        return _content_response(ref, await rt.artifacts.get_bytes(auth, aid), inline=inline)

    # ------------------------------------------------------------------ phase 2 always-on
    async def _p2(
        request: Request,
        principal: Principal,
        state: BffState,
        method: str,
        path: str,
        *,
        body: _Body | None = None,
        params: Mapping[str, Any] | None = None,
    ) -> JSONResponse:
        result = await state.p2.forward(
            principal,
            method,
            path,
            headers=request.headers,
            # only declared, explicitly-sent fields cross the boundary (no user_id)
            json_body=body.model_dump(exclude_unset=True) if body is not None else None,
            params={k: v for k, v in (params or {}).items() if v is not None},
        )
        return JSONResponse(result.body, status_code=result.status_code)

    @app.post(f"{API}/timers", status_code=201)
    async def p2_create_timer(
        body: TimerBody, request: Request, principal: Phase2Principal, state: State
    ) -> JSONResponse:
        return await _p2(request, principal, state, "POST", "/timers", body=body)

    @app.get(f"{API}/timers")
    async def p2_list_timers(
        request: Request,
        principal: Phase2Principal,
        state: State,
        active_only: bool | None = None,
    ) -> JSONResponse:
        params = {"active_only": str(active_only).lower() if active_only is not None else None}
        return await _p2(request, principal, state, "GET", "/timers", params=params)

    # literal sub-paths are registered before ``/timers/{timer_id}/...``
    @app.post(f"{API}/timers/refresh-token")
    async def p2_refresh_token(
        request: Request, principal: Phase2Principal, state: State
    ) -> JSONResponse:
        return await _p2(request, principal, state, "POST", "/timers/refresh-token")

    @app.post(f"{API}/timers/tick")
    async def p2_tick(request: Request, principal: Phase2Principal, state: State) -> JSONResponse:
        return await _p2(request, principal, state, "POST", "/timers/tick")

    @app.post(f"{API}/timers/{{timer_id}}/pause")
    async def p2_pause_timer(
        timer_id: str, request: Request, principal: Phase2Principal, state: State
    ) -> JSONResponse:
        return await _p2(request, principal, state, "POST", f"/timers/{_seg(timer_id)}/pause")

    @app.post(f"{API}/timers/{{timer_id}}/resume")
    async def p2_resume_timer(
        timer_id: str, request: Request, principal: Phase2Principal, state: State
    ) -> JSONResponse:
        return await _p2(request, principal, state, "POST", f"/timers/{_seg(timer_id)}/resume")

    @app.delete(f"{API}/timers/{{timer_id}}")
    async def p2_delete_timer(
        timer_id: str, request: Request, principal: Phase2Principal, state: State
    ) -> JSONResponse:
        return await _p2(request, principal, state, "DELETE", f"/timers/{_seg(timer_id)}")

    @app.post(f"{API}/inbox", status_code=202)
    async def p2_inbox(
        body: InboxBody, request: Request, principal: Phase2Principal, state: State
    ) -> JSONResponse:
        return await _p2(request, principal, state, "POST", "/inbox", body=body)

    @app.get(f"{API}/notifications")
    async def p2_notifications(
        request: Request,
        principal: Phase2Principal,
        state: State,
        unread_only: bool | None = None,
    ) -> JSONResponse:
        params = {"unread_only": str(unread_only).lower() if unread_only is not None else None}
        return await _p2(request, principal, state, "GET", "/notifications", params=params)

    @app.post(f"{API}/notifications/{{notification_id}}/read")
    async def p2_mark_read(
        notification_id: str, request: Request, principal: Phase2Principal, state: State
    ) -> JSONResponse:
        path = f"/notifications/{_seg(notification_id)}/read"
        return await _p2(request, principal, state, "POST", path)


app = create_app()
