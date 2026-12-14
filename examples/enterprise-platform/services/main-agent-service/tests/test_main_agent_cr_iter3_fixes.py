"""Regression tests for Codebase Fix Iteration 3 — Main Agent Service.

Covers:
- C3-1: POST /api/v1/timers/tick scoped to caller's tenant (AlwaysOnWorker.tick user_id filter)
- C3-3: HTTP POST /api/v1/timers validation parity (quota, delay_seconds bounds, 48-firing cron gap)
- C3-10: httpx.AsyncClient created for HTTP sandbox closed on shutdown
- C3-13: InputGuardrailHook fail-closed when REDACT returns empty/whitespace redacted_text
- C3-15: TKMSPlugin fail-closed on explicit empty spaces=()
- C3-18: evidences_from_path stops at turn boundary
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import pytest
from main_agent_service.app import create_main_agent_runtime
from main_agent_service.config import ServiceSettings
from main_agent_service.plugins.evidence import (
    EVIDENCE_METADATA_KEY,
    EvidencePool,
    evidence_to_dict,
    evidences_from_path,
)
from main_agent_service.plugins.guardrail_plugin import InputGuardrailHook
from main_agent_service.plugins.tkms_plugin import TKMSPlugin
from test_main_agent_service import bearer, make_service

from agent_harness.adapters.outbound.minio_artifact import InMemoryArtifactStoreAdapter
from agent_harness.application.hook_bus import HookAction, HookContext, HookPoint
from agent_harness.domain.artifact import EvidenceItem, EvidenceSourceType
from agent_harness.domain.auth import AuthContext, CapabilitySet
from agent_harness.domain.execution import GuardrailAction, GuardrailVerdict
from agent_harness.domain.session import NodeType, SessionNode

CRON_BODY = {
    "kind": "cron",
    "name": "weekly report",
    "prompt": "Summarise this week.",
    "cron_expr": "0 9 * * 1",
}


@pytest.fixture
def world(tmp_path: Path):
    return make_service(tmp_path)


@pytest.fixture
async def client(world):
    service, _, _ = world
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=service.fastapi_app()),
        base_url="http://main-agent",
    ) as c:
        yield c


# =============================================================================== C3-1


async def test_http_tick_only_fires_callers_own_timers(world, client: httpx.AsyncClient) -> None:
    """C3-1: Bob's POST /api/v1/timers/tick must not execute, observe, or lease Alice's timers."""
    service, _, _ = world
    resp = await client.post(
        "/api/v1/timers",
        json={**CRON_BODY, "fire_immediately": True},
        headers=bearer("alice"),
    )
    assert resp.status_code == 201, resp.text

    bob_tick = await client.post("/api/v1/timers/tick", headers=bearer("bob"))
    assert bob_tick.status_code == 200, bob_tick.text
    assert bob_tick.json()["due_timers"] == 0
    assert bob_tick.json()["executed_runs"] == 0

    # Alice's timer is still unleased and fires on Alice's own tick
    alice_tick = await client.post("/api/v1/timers/tick", headers=bearer("alice"))
    assert alice_tick.status_code == 200, alice_tick.text
    assert alice_tick.json()["due_timers"] == 1
    assert alice_tick.json()["executed_runs"] == 1

    # Unscoped worker.tick() (scheduler mode) still processes all tenants
    for user in ("alice", "bob"):
        r = await client.post(
            "/api/v1/timers",
            json={**CRON_BODY, "name": f"{user}-sched", "fire_immediately": True},
            headers=bearer(user),
        )
        assert r.status_code == 201, r.text
    sched = await service.always_on_worker.tick()
    assert sched.due_timers == 2
    assert sched.executed_runs == 2


# =============================================================================== C3-3


async def test_http_create_timer_quota_delay_and_cron_gap_validation(
    client: httpx.AsyncClient,
) -> None:
    """C3-3: POST /api/v1/timers enforces 20-timer quota, delay bounds, and 48-firing cron gap."""
    # 1. Delay > 365 days rejected with 400
    too_far = await client.post(
        "/api/v1/timers",
        json={
            "kind": "follow_up",
            "name": "far future",
            "prompt": "later",
            "delay_seconds": 365 * 86_400 + 1,
        },
        headers=bearer("alice"),
    )
    assert too_far.status_code == 400, too_far.text

    # 2. Sub-5-minute cron rejected with 400 (even with fire_immediately=True)
    for bad_cron in ("* * * * *", "*/2 * * * *", "0,10,11,12 * * * *"):
        bad = await client.post(
            "/api/v1/timers",
            json={**CRON_BODY, "cron_expr": bad_cron, "fire_immediately": True},
            headers=bearer("alice"),
        )
        assert bad.status_code == 400, (bad_cron, bad.text)

    # 3. Quota: 20 active timers allowed, 21st rejected with 400
    for i in range(20):
        ok = await client.post(
            "/api/v1/timers",
            json={**CRON_BODY, "name": f"job-{i}"},
            headers=bearer("bob"),
        )
        assert ok.status_code == 201, (i, ok.text)
    over = await client.post(
        "/api/v1/timers",
        json={**CRON_BODY, "name": "job-21"},
        headers=bearer("bob"),
    )
    assert over.status_code == 400, over.text


# =============================================================================== C3-10


async def test_http_sandbox_async_client_is_closed_on_shutdown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """C3-10: httpx.AsyncClient created for sandbox_mode='http' is closed on app shutdown."""
    created_clients: list[httpx.AsyncClient] = []
    real_async_client = httpx.AsyncClient

    class _TrackedAsyncClient(real_async_client):  # type: ignore[misc]
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            created_clients.append(self)

    monkeypatch.setattr(httpx, "AsyncClient", _TrackedAsyncClient)

    base = ServiceSettings.from_env()
    settings = ServiceSettings(
        service_name=base.service_name,
        llm_mode="mock",
        a2a_mode="mock",
        sandbox_mode="http",
        sandbox_url="http://sandbox.invalid:8080",
        agent_config_path=base.agent_config_path,
        system_prompt_path=base.system_prompt_path,
        skills_dir=base.skills_dir,
    )
    service = create_main_agent_runtime(settings)
    assert len(created_clients) == 1
    assert not created_clients[0].is_closed

    app = service.fastapi_app()
    async with app.router.lifespan_context(app):
        assert not created_clients[0].is_closed

    assert created_clients[0].is_closed


# =============================================================================== C3-13


class _EmptyRedactGuardrail:
    def __init__(self, redacted_text: str | None) -> None:
        self._redacted = redacted_text

    async def check_input(self, auth: AuthContext, text: str) -> GuardrailVerdict:
        return GuardrailVerdict(
            GuardrailAction.REDACT,
            reason="pii_only",
            redacted_text=self._redacted,
        )

    async def check_output(self, auth: AuthContext, text: str) -> GuardrailVerdict:
        return GuardrailVerdict(GuardrailAction.ALLOW)


@pytest.mark.parametrize("redacted_text", [None, "", "   \t\n  "])
async def test_input_guardrail_empty_redaction_fails_closed(redacted_text: str | None) -> None:
    """C3-13: REDACT verdict with empty/whitespace redacted_text must short-circuit block."""
    hook = InputGuardrailHook(_EmptyRedactGuardrail(redacted_text))
    ctx = HookContext(
        point=HookPoint.PRE_RUN,
        auth=AuthContext(user_id="alice"),
        payload={"text": "raw sensitive prompt"},
        session_id="s-1",
        turn_id="t-1",
    )
    result = await hook.handle(ctx)
    assert result is not None
    assert result.action is HookAction.SHORT_CIRCUIT
    assert "raw sensitive prompt" not in result.reason
    assert "pii_only" in result.reason


# =============================================================================== C3-15


@dataclass(frozen=True)
class _FakeTKMSChunk:
    doc_id: str
    title: str
    url: str
    chunk_index: int
    text: str
    score: float


@dataclass(frozen=True)
class _FakeTKMSResult:
    query: str
    chunks: tuple[_FakeTKMSChunk, ...]
    evidences: tuple[EvidenceItem, ...] = ()


class _NoSpaceTKMS:
    def __init__(self) -> None:
        self.calls = 0

    async def search(
        self,
        auth: AuthContext,
        query: str,
        *,
        top_k: int = 3,
        turn_id: str | None = None,
        tool_call_id: str | None = None,
        spaces: list[str] | None = None,
    ) -> _FakeTKMSResult:
        self.calls += 1
        return _FakeTKMSResult(
            query=query,
            chunks=(
                _FakeTKMSChunk(
                    doc_id="doc-1",
                    title="Secret Runbook",
                    url="https://tkms.internal/doc-1",
                    chunk_index=0,
                    text="Confidential text without space attribute",
                    score=0.99,
                ),
            ),
            evidences=(),
        )


@dataclass(frozen=True)
class _FakeToolContext:
    auth: AuthContext
    session_id: str
    branch_id: str
    turn_id: str
    node_id: str
    tool_call_id: str
    tool_params: dict[str, Any]


async def test_tkms_plugin_fails_closed_on_empty_spaces() -> None:
    """C3-15: Explicit empty spaces=() returns empty results and never leaks space-less chunks."""
    tkms = _NoSpaceTKMS()
    artifacts = InMemoryArtifactStoreAdapter()
    pool = EvidencePool()
    plugin = TKMSPlugin(tkms, artifacts, pool)
    auth = AuthContext(
        user_id="alice",
        capabilities=CapabilitySet(mcp_tools=frozenset({"search_tkms"})),
    )
    ctx = _FakeToolContext(
        auth=auth,
        session_id="s-1",
        branch_id="b-1",
        turn_id="t-1",
        node_id="n-1",
        tool_call_id="tc-1",
        tool_params={"spaces": []},
    )
    out = await plugin.search_tkms(ctx, {"query": "runbook"})  # type: ignore[arg-type]
    assert out.metadata[EVIDENCE_METADATA_KEY] == []
    assert out.metadata["tkms_paths"] == []
    assert out.metadata["spaces"] == []
    assert "Secret Runbook" not in out.content
    assert tkms.calls == 0


# =============================================================================== C3-18


def test_evidences_from_path_stops_at_next_turn_boundary() -> None:
    """C3-18: evidences_from_path must not collect evidences from subsequent turns."""
    ev1 = EvidenceItem(
        source_type=EvidenceSourceType.TKMS,
        source_title="Turn 1 Doc",
        source_locator="https://tkms.internal/1",
        excerpt="Turn 1 excerpt",
        turn_id="turn-1",
        tool_call_id="tc-1",
    )
    ev2 = EvidenceItem(
        source_type=EvidenceSourceType.TKMS,
        source_title="Turn 2 Doc",
        source_locator="https://tkms.internal/2",
        excerpt="Turn 2 excerpt",
        turn_id="turn-2",
        tool_call_id="tc-2",
    )
    path = [
        SessionNode(
            id="n1",
            session_id="s-1",
            node_type=NodeType.USER,
            payload={"turn_id": "turn-1", "text": "q1"},
        ),
        SessionNode(
            id="n2",
            session_id="s-1",
            node_type=NodeType.TOOL_RESULT,
            payload={"metadata": {EVIDENCE_METADATA_KEY: [evidence_to_dict(ev1)]}},
        ),
        SessionNode(
            id="n3",
            session_id="s-1",
            node_type=NodeType.ASSISTANT,
            payload={"turn_id": "turn-1", "text": "a1", "final": True},
        ),
        SessionNode(
            id="n4",
            session_id="s-1",
            node_type=NodeType.USER,
            payload={"turn_id": "turn-2", "text": "q2"},
        ),
        SessionNode(
            id="n5",
            session_id="s-1",
            node_type=NodeType.TOOL_RESULT,
            payload={"metadata": {EVIDENCE_METADATA_KEY: [evidence_to_dict(ev2)]}},
        ),
    ]
    collected = evidences_from_path(path, "turn-1")
    assert [e.source_title for e in collected] == ["Turn 1 Doc"]
