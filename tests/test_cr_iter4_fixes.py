"""Regression tests for Codebase Review Iteration 4 approved fixes.

Covers C4-3, C4-4, C4-5, C4-6, C4-7, C4-8, C4-11, and C4-14 with pure in-memory fakes.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import timedelta
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from agent_harness.adapters.inbound.a2a_server import (
    A2ATaskContext,
    A2ATaskResult,
    AgentCard,
    _parse_task,
    _parse_ticket,
    create_a2a_app,
)
from agent_harness.adapters.inbound.auth import (
    Authenticator,
    HS256JWTVerifier,
    MockSSOTokenVerifier,
    mint_hs256_jwt,
)
from agent_harness.adapters.inbound.fastapi_sse import (
    _STREAM_QUEUE_MAXSIZE,
    _turn_event_stream,
    create_main_agent_app,
)
from agent_harness.adapters.mocks.mock_aaa import MockAAAPermissionAdapter
from agent_harness.adapters.outbound.pg_session_tree import InMemorySessionStoreAdapter
from agent_harness.app import AgentApp, HarnessPorts
from agent_harness.application.context_assembler import SUMMARY_KEY, ContextAssembler
from agent_harness.application.hook_bus import HookBus
from agent_harness.application.plugin_loader import PluginLoader
from agent_harness.application.tool_dispatcher import ToolRegistry
from agent_harness.domain.auth import AuthContext, CapabilitySet
from agent_harness.domain.common import is_uuid, new_id, utcnow
from agent_harness.domain.errors import AuthenticationError
from agent_harness.domain.events import StreamEvent, StreamEventType
from agent_harness.domain.session import NodeType, SessionNode
from agent_harness.domain.skill import PluginManifest, ToolDefinition
from agent_harness.domain.turn_plan import TurnPlan

SECRET = "super-secret-signing-key-iter4-tests"


def _sign_raw_jwt(payload_json: str, secret: str = SECRET) -> str:
    def _b64(b: bytes) -> str:
        return base64.urlsafe_b64encode(b).rstrip(b"=").decode("ascii")

    header = _b64(json.dumps({"alg": "HS256", "typ": "JWT"}).encode())
    payload = _b64(payload_json.encode())
    sig = hmac.new(secret.encode(), f"{header}.{payload}".encode("ascii"), hashlib.sha256).digest()
    return f"{header}.{payload}.{_b64(sig)}"


# ===================================================================== C4-3: A2A upload_ticket


def test_c4_3_parse_ticket_rejects_expired_bad_scheme_and_metadata_ip() -> None:
    future = (utcnow() + timedelta(minutes=10)).isoformat()
    past = (utcnow() - timedelta(seconds=5)).isoformat()

    # Valid future HTTPS ticket succeeds
    valid = _parse_ticket(
        {
            "url": "https://storage.internal.example/bucket/obj?sig=abc",
            "method": "PUT",
            "object_key": "tenant/obj.csv",
            "artifact_id": "art-1",
            "expires_at": future,
        }
    )
    assert valid is not None
    assert valid.object_key == "tenant/obj.csv"

    # Expired ticket rejected
    assert (
        _parse_ticket(
            {
                "url": "https://storage.internal.example/bucket/obj",
                "method": "PUT",
                "object_key": "k",
                "expires_at": past,
            }
        )
        is None
    )

    # Non-http/https schemes rejected
    for bad_url in (
        "file:///etc/passwd",
        "ftp://storage.internal.example/obj",
        "gopher://127.0.0.1:6379/_INFO",
    ):
        assert (
            _parse_ticket(
                {
                    "url": bad_url,
                    "method": "PUT",
                    "object_key": "k",
                    "expires_at": future,
                }
            )
            is None
        )

    # Cloud metadata link-local IP rejected (IPv4 and IPv4-mapped IPv6)
    for metadata_url in (
        "http://169.254.169.254/latest/meta-data/",
        "https://169.254.169.254/computeMetadata/v1/",
        "http://[::ffff:169.254.169.254]/latest/meta-data/",
    ):
        assert (
            _parse_ticket(
                {
                    "url": metadata_url,
                    "method": "PUT",
                    "object_key": "k",
                    "expires_at": future,
                }
            )
            is None
        )


def test_c4_3_parse_task_pops_upload_ticket_from_metadata() -> None:
    future = (utcnow() + timedelta(minutes=10)).isoformat()
    ctx = _parse_task(
        {
            "message": {
                "parts": [{"kind": "text", "text": "export report"}],
                "metadata": {
                    "safe_key": "hello",
                    "upload_ticket": {
                        "url": "https://storage.internal.example/presigned",
                        "method": "PUT",
                        "object_key": "a/b.csv",
                        "expires_at": future,
                    },
                },
            }
        },
        max_query_chars=10_000,
    )
    assert ctx.upload_ticket is not None
    assert "upload_ticket" not in ctx.metadata
    assert ctx.metadata["safe_key"] == "hello"

    # Even rejected tickets must be popped so raw capability dicts never leak
    ctx_rejected = _parse_task(
        {
            "message": {
                "parts": [{"kind": "text", "text": "export report"}],
                "metadata": {
                    "upload_ticket": {
                        "url": "http://169.254.169.254/latest/meta-data/",
                        "method": "PUT",
                        "object_key": "x",
                        "expires_at": future,
                    }
                },
            }
        },
        max_query_chars=10_000,
    )
    assert ctx_rejected.upload_ticket is None
    assert "upload_ticket" not in ctx_rejected.metadata


# ===================================================================== C4-4: plugin_loader entry_points


def test_c4_4_load_entry_points_preserves_tool_grant_required() -> None:
    async def _handler(_ctx: Any, _args: Any) -> str:
        return "ok"

    @dataclass
    class _McpPlugin:
        manifest: PluginManifest
        handlers: dict[str, Any]
        tool_grant_required: tuple[str, ...]

    manifest_direct = PluginManifest(
        plugin_id="mcp-direct",
        version="1.0.0",
        tools=(ToolDefinition(name="search_tkms", description="search"),),
    )
    manifest_factory = PluginManifest(
        plugin_id="mcp-factory",
        version="1.0.0",
        tools=(ToolDefinition(name="secret_tool", description="secret"),),
    )

    plugin_direct = _McpPlugin(
        manifest=manifest_direct,
        handlers={"search_tkms": _handler},
        tool_grant_required=("search_tkms",),
    )

    def _factory() -> _McpPlugin:
        return _McpPlugin(
            manifest=manifest_factory,
            handlers={"secret_tool": _handler},
            tool_grant_required=("secret_tool",),
        )

    fake_eps = [
        SimpleNamespace(name="ep-direct", load=lambda: plugin_direct),
        SimpleNamespace(name="ep-factory", load=lambda: _factory),
    ]

    registry = ToolRegistry()
    loader = PluginLoader(registry, HookBus())
    report = loader.load_entry_points(entry_points=lambda group: fake_eps)

    assert not report.failures
    assert len(report.loaded) == 2

    no_grant_auth = AuthContext(user_id="bob", sso_token="tok")
    with_grant_auth = AuthContext(
        user_id="alice",
        sso_token="tok",
        capabilities=CapabilitySet(mcp_tools=frozenset({"search_tkms", "secret_tool"})),
    )

    assert [t.name for t in registry.visible_definitions(no_grant_auth)] == []
    assert sorted(t.name for t in registry.visible_definitions(with_grant_auth)) == [
        "search_tkms",
        "secret_tool",
    ]


# ===================================================================== C4-5: TurnPlan identity scrubbing


def test_c4_5_turn_plan_scrubs_normalized_identity_keys() -> None:
    plan = TurnPlan(
        tool_params={
            "search": {
                "query": "roadmap",
                "ssoToken": "stolen-1",
                "tenant-id": "tenant-x",
                "tenantId": "tenant-y",
                "authContext": {"role": "admin"},
                "ownerId": "other-user",
                "user-id": "victim",
                "user.id": "victim2",
                "nested": {
                    "keep": 42,
                    "sso-token": "stolen-2",
                    "Owner_Id": "evil",
                },
            }
        },
        a2a_metadata={
            "finance_agent": {
                "region": "north",
                "ssoToken": "stolen-3",
                "auth-context": "forged",
                "tenant_id": "t1",
            }
        },
    )
    assert dict(plan.params_for_tool("search")) == {"query": "roadmap", "nested": {"keep": 42}}
    assert dict(plan.metadata_for_agent("finance_agent")) == {"region": "north"}


# ===================================================================== C4-6: JWT NaN/Infinity/bool


@pytest.mark.asyncio
async def test_c4_6_jwt_rejects_nan_infinity_and_bool_times() -> None:
    verifier = HS256JWTVerifier(SECRET, clock=lambda: 1_700_000_000.0)

    # Raw JSON NaN / Infinity / -Infinity in exp or nbf must be rejected
    for raw_payload in (
        '{"sub":"alice","exp":NaN}',
        '{"sub":"alice","exp":Infinity}',
        '{"sub":"alice","exp":-Infinity}',
        '{"sub":"alice","exp":1700000100,"nbf":NaN}',
        '{"sub":"alice","exp":1700000100,"nbf":Infinity}',
    ):
        token = _sign_raw_jwt(raw_payload)
        with pytest.raises(AuthenticationError):
            await verifier.verify(token)

    # Boolean exp / nbf must be rejected
    for claims in (
        {"sub": "alice", "exp": True},
        {"sub": "alice", "exp": False},
        {"sub": "alice", "exp": 1_700_000_100, "nbf": True},
        {"sub": "alice", "exp": 1_700_000_100, "nbf": False},
    ):
        token = mint_hs256_jwt(claims, SECRET)
        with pytest.raises(AuthenticationError):
            await verifier.verify(token)

    # Direct _check_times defense-in-depth against non-finite floats and bools
    for bad_claims in (
        {"exp": float("nan")},
        {"exp": float("inf")},
        {"exp": True},
        {"exp": 1_700_000_100, "nbf": float("nan")},
        {"exp": 1_700_000_100, "nbf": True},
    ):
        with pytest.raises(AuthenticationError):
            verifier._check_times(bad_claims)


# ===================================================================== C4-7: Resilient shutdown


@pytest.mark.asyncio
async def test_c4_7_agent_app_lifespan_runs_shutdown_hooks_even_on_turn_service_error() -> None:
    events: list[str] = []

    async def _bad_turn_shutdown() -> None:
        events.append("turn_service.shutdown")
        raise RuntimeError("drain failed")

    async def _bad_hook() -> None:
        events.append("hook_2")
        raise RuntimeError("hook 2 failed")

    async def _good_hook() -> None:
        events.append("hook_1")

    app = AgentApp.for_main_agent(name="test", description="test", ports=HarnessPorts())
    app._runtime = SimpleNamespace(turn_service=SimpleNamespace(shutdown=_bad_turn_shutdown))  # type: ignore[assignment]
    app.add_lifecycle(shutdown=_good_hook)
    app.add_lifecycle(shutdown=_bad_hook)

    async with app._lifespan(None):
        pass

    assert events == ["turn_service.shutdown", "hook_2", "hook_1"]


@pytest.mark.asyncio
async def test_c4_7_agent_app_lifespan_runs_shutdown_on_partial_startup_failure() -> None:
    events: list[str] = []

    async def _start_1() -> None:
        events.append("start_1")

    async def _start_2() -> None:
        events.append("start_2")
        raise RuntimeError("startup boom")

    async def _stop_1() -> None:
        events.append("stop_1")

    app = AgentApp.for_main_agent(name="test", description="test", ports=HarnessPorts())
    app.add_lifecycle(startup=_start_1, shutdown=_stop_1)
    app.add_lifecycle(startup=_start_2)

    with pytest.raises(RuntimeError, match="startup boom"):
        async with app._lifespan(None):
            pass

    assert events == ["start_1", "start_2", "stop_1"]


@pytest.mark.asyncio
async def test_c4_7_bff_lifespan_closes_runtime_when_phase2_and_dispatcher_fail() -> None:
    from backend_bff.app import create_app
    from backend_bff.runtime import BffSettings, build_memory_runtime

    closed: list[str] = []

    class _FailingCloser:
        def __init__(self, name: str) -> None:
            self._name = name

        async def aclose(self) -> None:
            closed.append(self._name)
            raise RuntimeError(f"{self._name} failed")

    base_runtime = build_memory_runtime(BffSettings())

    class _TrackedRuntime:
        def __getattr__(self, name: str) -> Any:
            return getattr(base_runtime, name)

        async def aclose(self) -> None:
            closed.append("runtime")
            await base_runtime.aclose()

    app = create_app(
        settings=BffSettings(),
        runtime=_TrackedRuntime(),  # type: ignore[arg-type]
        dispatcher=_FailingCloser("dispatcher"),  # type: ignore[arg-type]
        phase2_gateway=_FailingCloser("phase2"),  # type: ignore[arg-type]
    )

    async with app.router.lifespan_context(app):
        pass

    assert closed == ["phase2", "dispatcher", "runtime"]


# ===================================================================== C4-8: Bounded SSE + sentinel + pre-launch check


@pytest.mark.asyncio
async def test_c4_8_turn_event_stream_exits_promptly_when_bus_ends_without_terminal() -> None:
    assert _STREAM_QUEUE_MAXSIZE == 2_000

    class _ShortBus:
        async def replay_and_stream(
            self, auth: AuthContext, session_id: str, after_event_id: str | None
        ) -> AsyncIterator[StreamEvent]:
            yield StreamEvent(
                session_id=session_id,
                turn_id="turn-1",
                event_type=StreamEventType.TEXT_DELTA,
                payload={"text": "working..."},
            )
            # Ends without DONE / ERROR / HITL_PROMPT

    auth = AuthContext(user_id="alice", sso_token="tok")
    frames: list[str] = []
    async with asyncio.timeout(2.0):
        async for frame in _turn_event_stream(
            _ShortBus(),  # type: ignore[arg-type]
            auth,
            "sess-1",
            "turn-1",
            keepalive_seconds=5.0,
            max_seconds=3600.0,
        ):
            frames.append(frame)

    assert len(frames) == 1
    assert "text_delta" in frames[0]


@pytest.mark.asyncio
async def test_c4_8_bus_check_runs_before_launching_turn() -> None:
    called: list[str] = []

    class _SpyTurnService:
        async def start_turn(self, *_args: Any, **_kwargs: Any) -> Any:
            called.append("start_turn")
            raise AssertionError("start_turn must not be called when bus is None and SSE requested")

        async def resume_turn(self, *_args: Any, **_kwargs: Any) -> Any:
            called.append("resume_turn")
            raise AssertionError(
                "resume_turn must not be called when bus is None and SSE requested"
            )

        async def submit_hitl_response(self, *_args: Any, **_kwargs: Any) -> Any:
            called.append("submit_hitl")
            raise AssertionError(
                "submit_hitl_response must not be called when bus is None and SSE requested"
            )

    app = create_main_agent_app(
        _SpyTurnService(),  # type: ignore[arg-type]
        Authenticator(MockSSOTokenVerifier(), MockAAAPermissionAdapter()),
        bus=None,
    )
    headers = {"Authorization": "Bearer mock-sso:alice"}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        r1 = await client.post(
            "/internal/v1/turns/run",
            headers=headers,
            json={"session_id": "s1", "user_message": "hi", "stream": True},
        )
        r2 = await client.post(
            "/internal/v1/turns/resume",
            headers={**headers, "Accept": "text/event-stream"},
            json={"session_id": "s1"},
        )
        r3 = await client.post(
            "/internal/v1/turns/hitl",
            headers=headers,
            json={"session_id": "s1", "turn_id": "t1", "answer": "yes", "stream": True},
        )

    assert r1.status_code == 422
    assert r2.status_code == 422
    assert r3.status_code == 422
    assert called == []


# ===================================================================== C4-11: X-Request-ID sanitization


@pytest.mark.asyncio
async def test_c4_11_request_id_sanitization_in_fastapi_sse_and_a2a() -> None:
    seen_ids: list[str | None] = []

    class _DummyService:
        async def cancel_turn(self, auth: AuthContext, _session_id: str) -> None:
            seen_ids.append(auth.request_id)

    sse_app = create_main_agent_app(
        _DummyService(),  # type: ignore[arg-type]
        Authenticator(MockSSOTokenVerifier(), MockAAAPermissionAdapter()),
    )
    auth_hdr = {"Authorization": "Bearer mock-sso:alice"}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=sse_app), base_url="http://test"
    ) as client:
        good = await client.post(
            "/internal/v1/turns/cancel",
            headers={**auth_hdr, "X-Request-ID": "req-123.abc_456"},
            json={"session_id": "s1"},
        )
        assert good.status_code == 202
        assert good.headers["X-Request-ID"] == "req-123.abc_456"

        bad = await client.post(
            "/internal/v1/turns/cancel",
            headers={**auth_hdr, "X-Request-ID": "evil log<script>"},
            json={"session_id": "s1"},
        )
        assert bad.status_code == 202
        assert bad.headers["X-Request-ID"] != "evil log<script>"
        assert is_uuid(bad.headers["X-Request-ID"])

        too_long = await client.post(
            "/internal/v1/turns/cancel",
            headers={**auth_hdr, "X-Request-ID": "a" * 129},
            json={"session_id": "s1"},
        )
        assert too_long.status_code == 202
        assert is_uuid(too_long.headers["X-Request-ID"])

    assert seen_ids[0] == "req-123.abc_456"
    assert is_uuid(seen_ids[1])
    assert is_uuid(seen_ids[2])

    # A2A server sanitization
    a2a_seen: list[str | None] = []

    async def _handler(auth: AuthContext, _ctx: A2ATaskContext) -> A2ATaskResult:
        a2a_seen.append(auth.request_id)
        return A2ATaskResult(text="done")

    a2a_app = create_a2a_app(
        AgentCard(name="finance_agent", description="Finance"),
        _handler,
        Authenticator(MockSSOTokenVerifier(), MockAAAPermissionAdapter()),
        enforce_agent_grant=False,
    )
    payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "message/send",
        "params": {"message": {"parts": [{"kind": "text", "text": "hello"}]}},
    }
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=a2a_app), base_url="http://test"
    ) as client:
        r_good = await client.post(
            "/a2a",
            headers={**auth_hdr, "X-Request-ID": "trace_01.ok-9"},
            json=payload,
        )
        r_bad = await client.post(
            "/a2a",
            headers={**auth_hdr, "X-Request-ID": "bad id; injected"},
            json=payload,
        )
    assert r_good.status_code == 200
    assert r_bad.status_code == 200
    assert a2a_seen[0] == "trace_01.ok-9"
    assert is_uuid(a2a_seen[1])


# ===================================================================== C4-14: ContextAssembler compaction & tokens


@pytest.mark.asyncio
async def test_c4_14_compaction_resilience_and_guardrail_token_counting() -> None:
    auth = AuthContext(user_id="alice", sso_token="tok")

    class _StubCompaction:
        def should_compact(self, _nodes: Any, _window: int) -> bool:
            return True

        async def compact(
            self,
            _auth: AuthContext,
            session_id: str,
            path: Any,
            previous_summary: str | None = None,
        ) -> SessionNode:
            return SessionNode(
                id=new_id(),
                session_id=session_id,
                parent_id=path[-1].id,
                node_type=NodeType.COMPACTION,
                payload={SUMMARY_KEY: "summary text"},
                first_kept_id=path[-1].id,
            )

    class _FailingMemory:
        async def load_session_snapshot(self, _auth: AuthContext) -> str:
            raise RuntimeError("transient memory DB error")

    store = InMemorySessionStoreAdapter()
    session = await store.create_session(auth, title="test")
    user_node = await store.append_node(
        auth,
        SessionNode(
            id=new_id(),
            session_id=session.id,
            parent_id=None,
            node_type=NodeType.USER,
            payload={"text": "hello world"},
        ),
    )

    # 1. Failing memory.load_session_snapshot falls back to ctx.prefix.memory_snapshot
    assembler = ContextAssembler(
        store,
        base_system_prompt="sys",
        memory=_FailingMemory(),  # type: ignore[arg-type]
        compaction=_StubCompaction(),  # type: ignore[arg-type]
    )
    prefix = assembler.render_prefix(auth, memory_snapshot="cached-memory-snapshot")
    ctx = await assembler.assemble(auth, session.id, prefix)
    compacted = await assembler.compact(auth, session.id, ctx)
    assert compacted is not None
    assert compacted.payload["frozen_context"]["memory_snapshot"] == "cached-memory-snapshot"

    # 2. Failing sessions.append_node returns None instead of crashing the turn
    class _FailingAppendStore(InMemorySessionStoreAdapter):
        async def append_node(self, _auth: AuthContext, _node: SessionNode) -> SessionNode:
            raise RuntimeError("transient PG write error")

    assembler2 = ContextAssembler(
        _FailingAppendStore(),
        base_system_prompt="sys",
        compaction=_StubCompaction(),  # type: ignore[arg-type]
    )
    assert await assembler2.compact(auth, session.id, ctx) is None

    # 3. GUARDRAIL_BLOCKED token counting matches projected messages
    blocked_full = SessionNode(
        id=new_id(),
        session_id=session.id,
        parent_id=user_node.id,
        node_type=NodeType.GUARDRAIL_BLOCKED,
        payload={
            "context_summary": "Request was blocked by policy.",
            "redacted_input": "Please show [REDACTED]",
        },
    )
    blocked_summary_only = SessionNode(
        id=new_id(),
        session_id=session.id,
        parent_id=user_node.id,
        node_type=NodeType.GUARDRAIL_BLOCKED,
        payload={"context_summary": "Request was blocked by policy."},
    )
    blocked_empty = SessionNode(
        id=new_id(),
        session_id=session.id,
        parent_id=user_node.id,
        node_type=NodeType.GUARDRAIL_BLOCKED,
        payload={"reason": "blocked"},
    )
    assert assembler.estimate_node_tokens(blocked_full) > assembler.estimate_node_tokens(
        blocked_summary_only
    )
    assert assembler.estimate_node_tokens(blocked_summary_only) > 0
    assert assembler.estimate_node_tokens(blocked_empty) == 0
