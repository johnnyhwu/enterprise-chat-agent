"""Milestone 1 core tests: hexagonal purity, session tree, checkpoints, pending
queue, 6-layer HookBus, cross-tenant isolation, and Postgres adapter SQL contract.
"""

from __future__ import annotations

import ast
import asyncio
import dataclasses
import inspect
import subprocess
import sys
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

import agent_harness
from agent_harness.adapters.outbound.pg_session_tree import (
    SET_LOCAL_TENANT_SQL,
    InMemorySessionStoreAdapter,
    PostgresSessionTreeAdapter,
)
from agent_harness.application.hook_bus import (
    AfterToolHook,
    FailurePolicy,
    Hook,
    HookBus,
    HookContext,
    HookPoint,
    HookResult,
    OnErrorHook,
    PostTurnHook,
    PreRunHook,
    PreToolHook,
    PreTurnHook,
)
from agent_harness.domain import (
    INTERRUPTED_TOOL_MESSAGE,
    AuthContext,
    CapabilitySet,
    CheckpointNotFoundError,
    CheckpointPhase,
    CheckpointPhaseError,
    ConcurrencyConflictError,
    DomainAgentInfo,
    HookExecutionError,
    InjectionMode,
    InvalidStateTransitionError,
    NodeNotFoundError,
    NodeType,
    NotFoundError,
    PathTraversalError,
    PendingInputNotFoundError,
    PendingStatus,
    SessionNode,
    SessionNotFoundError,
    StreamEvent,
    StreamEventType,
    ToolCallRecord,
    ToolResultRecord,
    TurnCheckpoint,
    TurnStatus,
    ValidationError,
    build_object_key,
    new_id,
    normalize_virtual_path,
)
from agent_harness.domain.errors import AuthenticationError
from agent_harness.domain.skill import (
    SkillDefinition,
    SkillScope,
    ToolDefinition,
    resolve_layered_skills,
)
from agent_harness.ports import PendingQueuePort, SessionStorePort

PKG_ROOT = Path(agent_harness.__file__).parent
FORBIDDEN_INFRA = {
    "fastapi",
    "starlette",
    "asyncpg",
    "redis",
    "minio",
    "httpx",
    "pydantic",
    "pydantic_ai",
    "pydantic_settings",
    "uvicorn",
    "yaml",
    "sqlalchemy",
}

ALICE = AuthContext(user_id="alice", sso_token="tok-alice")
BOB = AuthContext(user_id="bob", sso_token="tok-bob")


@pytest.fixture
def store() -> InMemorySessionStoreAdapter:
    return InMemorySessionStoreAdapter()


def _node(
    session_id: str, parent_id: str | None, text: str, kind: NodeType = NodeType.USER
) -> SessionNode:
    return SessionNode(
        session_id=session_id, parent_id=parent_id, node_type=kind, payload={"text": text}
    )


async def _chain(
    store: InMemorySessionStoreAdapter, auth: AuthContext, sid: str, n: int
) -> list[SessionNode]:
    nodes: list[SessionNode] = []
    parent = None
    for i in range(n):
        kind = NodeType.USER if i % 2 == 0 else NodeType.ASSISTANT
        node = await store.append_node(auth, _node(sid, parent, f"n{i + 1}", kind))
        nodes.append(node)
        parent = node.id
    return nodes


# =============================================================================== 1. purity


def _imported_modules(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    mods: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            mods.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0, f"{path}: relative imports are not allowed"
            mods.append(node.module or "")
    return mods


def _layer_files(layer: str) -> list[Path]:
    files = sorted((PKG_ROOT / layer).rglob("*.py"))
    assert files, f"no files found for layer {layer}"
    return files


@pytest.mark.parametrize(
    ("layer", "allowed_internal"),
    [
        ("domain", ("agent_harness.domain",)),
        ("ports", ("agent_harness.domain", "agent_harness.ports")),
        (
            "application",
            ("agent_harness.domain", "agent_harness.ports", "agent_harness.application"),
        ),
    ],
)
def test_hexagonal_import_purity(layer: str, allowed_internal: tuple[str, ...]) -> None:
    violations: list[str] = []
    for path in _layer_files(layer):
        for mod in _imported_modules(path):
            top = mod.split(".")[0]
            if top in FORBIDDEN_INFRA:
                violations.append(f"{path.name}: infra import {mod}")
            elif top == "agent_harness":
                if not any(mod == a or mod.startswith(a + ".") for a in allowed_internal):
                    violations.append(f"{path.name}: crosses boundary via {mod}")
            elif top not in sys.stdlib_module_names and top != "__future__":
                violations.append(f"{path.name}: third-party import {mod}")
    assert violations == []


def test_domain_ports_application_load_without_infra_modules() -> None:
    code = (
        "import sys, agent_harness.domain, agent_harness.ports, agent_harness.application;"
        f"bad = sorted(m for m in sys.modules if m.split('.')[0] in {sorted(FORBIDDEN_INFRA)!r});"
        "print(','.join(bad))"
    )
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert out.stdout.strip() == ""


def test_ports_are_protocols_without_user_id_parameters() -> None:
    import agent_harness.ports as ports

    for name in ports.__all__:
        cls = getattr(ports, name)
        assert getattr(cls, "_is_protocol", False), f"{name} must be a typing.Protocol"
        for meth_name, meth in inspect.getmembers(cls, inspect.isfunction):
            if meth_name.startswith("_"):
                continue
            params = inspect.signature(meth).parameters
            assert "user_id" not in params, f"{name}.{meth_name} must take auth, not user_id"
            if name not in {"CompactionPort", "LLMEnginePort", "TelemetryPort", "MemoryPort"}:
                assert "auth" in params, f"{name}.{meth_name} must accept auth: AuthContext"


def test_adapters_satisfy_ports(store: InMemorySessionStoreAdapter) -> None:
    pg = PostgresSessionTreeAdapter(FakePool(lambda *_: None))
    for adapter in (store, pg):
        assert isinstance(adapter, SessionStorePort)
        assert isinstance(adapter, PendingQueuePort)


# =============================================================================== 2. domain


def test_auth_context_is_frozen_and_hides_token() -> None:
    with pytest.raises(dataclasses.FrozenInstanceError):
        ALICE.user_id = "bob"  # type: ignore[misc]
    assert "tok-alice" not in repr(ALICE)
    upgraded = ALICE.with_capabilities(CapabilitySet(skills=frozenset({"charts"})))
    assert upgraded.user_id == "alice" and upgraded.capabilities.allows_skill("charts")


@pytest.mark.parametrize(
    "bad", ["", " ", "a b", "x" * 129, "alice'; DROP TABLE sessions;--", None, 42]
)
def test_auth_context_rejects_malformed_user_id(bad: Any) -> None:
    with pytest.raises(AuthenticationError):
        AuthContext(user_id=bad)


def test_capability_set_checks() -> None:
    caps = CapabilitySet(
        domain_agents=(DomainAgentInfo("finance_agent", "finance"),),
        mcp_tools=frozenset({"search_tkms"}),
        scopes=frozenset({"charting"}),
    )
    assert caps.allows_agent("finance_agent") and not caps.allows_agent("hr_agent")
    assert caps.allows_tool("search_tkms") and not caps.allows_tool("drop_db")
    assert caps.has_scope(None) and caps.has_scope("charting") and not caps.has_scope("admin")


@pytest.mark.parametrize(
    "path",
    ["../etc/passwd", "/uploads/../../x", "a/../b", "..", "/a\\b", "/a\x00b", "", "/", "   "],
)
def test_virtual_path_traversal_rejected(path: str) -> None:
    with pytest.raises(PathTraversalError):
        normalize_virtual_path(path)


def test_virtual_path_normalisation() -> None:
    assert normalize_virtual_path("uploads/a.csv") == "/uploads/a.csv"
    assert normalize_virtual_path("//uploads/./x//a.csv") == "/uploads/x/a.csv"


def test_object_key_prefix_is_tenant_scoped() -> None:
    key = build_object_key(
        user_id="alice", session_id="s1", branch_id="b1", artifact_id="a1", filename="r.csv"
    )
    assert key == "users/alice/sessions/s1/branches/b1/artifacts/a1/r.csv"
    with pytest.raises(ValidationError):
        build_object_key(
            user_id="alice", session_id="s1", branch_id="b1", artifact_id="a1", filename="../x"
        )
    with pytest.raises(AuthenticationError):
        build_object_key(
            user_id="../bob", session_id="s", branch_id="b", artifact_id="a", filename="f"
        )


def test_tool_schema_may_not_accept_user_id() -> None:
    with pytest.raises(ValidationError):
        ToolDefinition("t", "d", {"type": "object", "properties": {"user_id": {"type": "string"}}})
    ToolDefinition("t", "d", {"type": "object", "properties": {"query": {"type": "string"}}})


def test_layered_skill_resolution() -> None:
    official = SkillDefinition("1", "charts", SkillScope.OFFICIAL, "1.0", "o")
    dept = SkillDefinition("2", "charts", SkillScope.DEPARTMENT, "1.0", "d")
    mine = SkillDefinition("3", "charts", SkillScope.USER, "1.0", "u", owner_id="alice")
    other = SkillDefinition("4", "sql", SkillScope.OFFICIAL, "1.0", "s")
    resolved = resolve_layered_skills([mine, official, other, dept])
    assert resolved["charts"].id == "3" and resolved["sql"].id == "4"
    with pytest.raises(ValidationError):
        SkillDefinition("5", "x", SkillScope.USER, "1.0", "u")  # user scope needs owner


def test_domain_thinking_never_enters_llm_context() -> None:
    ev = StreamEvent(StreamEventType.DOMAIN_THINKING, "s", "t", {"chunk": "…"})
    assert not ev.enters_llm_context
    assert StreamEvent("text_delta", "s", "t").enters_llm_context  # type: ignore[arg-type]


def test_session_node_invariants() -> None:
    with pytest.raises(ValidationError):
        SessionNode(session_id="s", node_type=NodeType.USER, payload={}, token_count=-1)
    with pytest.raises(ValidationError):
        SessionNode(session_id="s", node_type=NodeType.USER, payload={}, first_kept_id="x")
    nid = new_id()
    with pytest.raises(ValidationError):
        SessionNode(id=nid, session_id="s", node_type=NodeType.USER, payload={}, parent_id=nid)


# =============================================================================== 3. session tree


async def test_create_and_get_session(store: InMemorySessionStoreAdapter) -> None:
    s = await store.create_session(ALICE, title="Q3 revenue")
    assert s.user_id == "alice" and s.status is TurnStatus.IDLE and s.active_leaf_id is None
    assert await store.get_session(ALICE, s.id) == s
    assert await store.get_active_path(ALICE, s.id) == []
    with pytest.raises(ConcurrencyConflictError):
        await store.create_session(ALICE, session_id=s.id)
    with pytest.raises(ValidationError):
        await store.create_session(ALICE, title="  ")


async def test_append_builds_linear_path_and_moves_leaf(store: InMemorySessionStoreAdapter) -> None:
    s = await store.create_session(ALICE)
    nodes = await _chain(store, ALICE, s.id, 4)
    path = await store.get_active_path(ALICE, s.id)
    assert [n.id for n in path] == [n.id for n in nodes]
    assert len({n.branch_id for n in path}) == 1
    session = await store.get_session(ALICE, s.id)
    assert session.active_leaf_id == nodes[-1].id
    assert session.revision == 1 + 4


async def test_branching_on_edit_and_move_leaf(store: InMemorySessionStoreAdapter) -> None:
    """Spec §5.1: interrupt at n4, move leaf back to n3, write n6 on a new branch b2."""
    s = await store.create_session(ALICE)
    n1, n2, n3, n4, n5 = await _chain(store, ALICE, s.id, 5)
    b1 = n1.branch_id

    await store.move_leaf(ALICE, s.id, n3.id)
    assert [n.id for n in await store.get_active_path(ALICE, s.id)] == [n1.id, n2.id, n3.id]

    n6 = await store.append_node(ALICE, _node(s.id, n3.id, "edited question"))
    assert n6.branch_id != b1
    path = await store.get_active_path(ALICE, s.id)
    assert [n.id for n in path] == [n1.id, n2.id, n3.id, n6.id]

    # old branch is untouched and still reachable explicitly (append-only)
    old = await store.get_active_path(ALICE, s.id, leaf_id=n5.id)
    assert [n.id for n in old] == [n1.id, n2.id, n3.id, n4.id, n5.id]

    branches = {b.branch_id: b for b in await store.list_branches(ALICE, s.id)}
    assert set(branches) == {b1, n6.branch_id}
    assert branches[b1].leaf_node_id == n5.id and branches[b1].node_count == 5
    assert branches[b1].fork_node_id is None and not branches[b1].is_active
    b2 = branches[n6.branch_id]
    assert b2.fork_node_id == n3.id and b2.head_node_id == n6.id and b2.is_active

    # continuing on b2 stays on b2
    n7 = await store.append_node(ALICE, _node(s.id, n6.id, "answer", NodeType.ASSISTANT))
    assert n7.branch_id == n6.branch_id

    # switch back to b1 (UI "previous version")
    await store.move_leaf(ALICE, s.id, n5.id)
    active = [b for b in await store.list_branches(ALICE, s.id) if b.is_active]
    assert [b.branch_id for b in active] == [b1]


async def test_second_root_starts_new_branch(store: InMemorySessionStoreAdapter) -> None:
    s = await store.create_session(ALICE)
    r1 = await store.append_node(ALICE, _node(s.id, None, "first"))
    r2 = await store.append_node(ALICE, _node(s.id, None, "regenerated first"))
    assert r1.branch_id != r2.branch_id
    assert [n.id for n in await store.get_active_path(ALICE, s.id)] == [r2.id]


async def test_append_validates_parent_and_ids(store: InMemorySessionStoreAdapter) -> None:
    s = await store.create_session(ALICE)
    other = await store.create_session(ALICE)
    foreign = await store.append_node(ALICE, _node(other.id, None, "elsewhere"))
    with pytest.raises(NodeNotFoundError):
        await store.append_node(ALICE, _node(s.id, new_id(), "orphan"))
    with pytest.raises(NodeNotFoundError):
        await store.append_node(ALICE, _node(s.id, foreign.id, "cross-session parent"))
    with pytest.raises(SessionNotFoundError):
        await store.append_node(ALICE, _node(new_id(), None, "no session"))
    n = await store.append_node(ALICE, _node(s.id, None, "ok"))
    with pytest.raises(ConcurrencyConflictError):
        await store.append_node(ALICE, dataclasses.replace(_node(s.id, None, "dup"), id=n.id))
    with pytest.raises(ValidationError):
        await store.append_node(
            ALICE, SessionNode(session_id=s.id, node_type=NodeType.USER, payload={"x": object()})
        )


async def test_server_assigns_identity_and_branch(store: InMemorySessionStoreAdapter) -> None:
    s = await store.create_session(BOB)
    forged = SessionNode(
        session_id=s.id,
        node_type=NodeType.USER,
        payload={"t": 1},
        user_id="alice",
        branch_id="evil",
    )
    stored = await store.append_node(BOB, forged)
    assert stored.user_id == "bob" and stored.branch_id != "evil" and stored.created_at is not None


async def test_payloads_are_isolated_from_caller_mutation(
    store: InMemorySessionStoreAdapter,
) -> None:
    s = await store.create_session(ALICE)
    payload = {"text": "hi", "nested": {"k": [1]}}
    n = await store.append_node(
        ALICE, SessionNode(session_id=s.id, node_type=NodeType.USER, payload=payload)
    )
    payload["nested"]["k"].append(2)
    n.payload["nested"]["k"].append(3)  # type: ignore[index]
    fetched = await store.get_node(ALICE, s.id, n.id)
    assert fetched.payload == {"text": "hi", "nested": {"k": [1]}}


async def test_compaction_node_first_kept_must_exist(store: InMemorySessionStoreAdapter) -> None:
    s = await store.create_session(ALICE)
    n1, n2 = await _chain(store, ALICE, s.id, 2)
    comp = SessionNode(
        session_id=s.id,
        parent_id=n2.id,
        node_type=NodeType.COMPACTION,
        payload={"summary": "Goal: ..."},
        first_kept_id=n2.id,
    )
    stored = await store.append_node(ALICE, comp)
    assert stored.first_kept_id == n2.id
    bad = dataclasses.replace(comp, id=new_id(), first_kept_id=new_id())
    with pytest.raises(NodeNotFoundError):
        await store.append_node(ALICE, bad)


async def test_move_leaf_rejects_unknown_node(store: InMemorySessionStoreAdapter) -> None:
    s = await store.create_session(ALICE)
    await _chain(store, ALICE, s.id, 2)
    with pytest.raises(NodeNotFoundError):
        await store.move_leaf(ALICE, s.id, new_id())
    with pytest.raises(NodeNotFoundError):
        await store.get_active_path(ALICE, s.id, leaf_id=new_id())


async def test_cross_session_list_search_read(store: InMemorySessionStoreAdapter) -> None:
    s1 = await store.create_session(ALICE, title="Budget review")
    s2 = await store.create_session(ALICE, title="Hiring plan")
    await store.append_node(ALICE, _node(s2.id, None, "Quarterly EBITDA margin"))
    listed = await store.list_sessions(ALICE)
    assert [s.id for s in listed] == [s2.id, s1.id]  # most recently updated first
    assert [s.id for s in await store.list_sessions(ALICE, limit=1, offset=1)] == [s1.id]
    assert [s.id for s in await store.search_sessions(ALICE, "budget")] == [s1.id]
    assert [s.id for s in await store.search_sessions(ALICE, "ebitda")] == [s2.id]
    assert await store.search_sessions(ALICE, "nonexistent") == []
    with pytest.raises(ValidationError):
        await store.search_sessions(ALICE, "  ")
    with pytest.raises(ValidationError):
        await store.list_sessions(ALICE, limit=0)
    nodes = await _chain(store, ALICE, s1.id, 3)
    assert [n.id for n in await store.read_session(ALICE, s1.id, max_nodes=2)] == [
        nodes[1].id,
        nodes[2].id,
    ]


async def test_update_session_status_with_optimistic_lock(
    store: InMemorySessionStoreAdapter,
) -> None:
    s = await store.create_session(ALICE)
    turn = new_id()
    running = await store.update_session_status(
        ALICE, s.id, TurnStatus.RUNNING, active_turn_id=turn, expected_revision=s.revision
    )
    assert running.status is TurnStatus.RUNNING and running.active_turn_id == turn
    with pytest.raises(ConcurrencyConflictError):
        await store.update_session_status(
            ALICE, s.id, TurnStatus.IDLE, expected_revision=s.revision
        )


# =============================================================================== 4. checkpoints


def _ckpt(
    sid: str, turn: str, phase: CheckpointPhase, it: int = 0, calls=(), results=(), queue=()
) -> TurnCheckpoint:
    return TurnCheckpoint(
        turn_id=turn,
        session_id=sid,
        phase=phase,
        iteration=it,
        pending_tool_calls=tuple(calls),
        completed_tool_results=tuple(results),
        consumed_queue_ids=tuple(queue),
    )


C1 = ToolCallRecord("c1", "read_file", {"path": "/uploads/a.csv"})
C2 = ToolCallRecord("c2", "exec", {"code": "print(1)"})
C3 = ToolCallRecord("c3", "grep", {"pattern": "x"})
R1 = ToolResultRecord("c1", "read_file", "a,b\n1,2")
R2 = ToolResultRecord("c2", "exec", "1")
R3 = ToolResultRecord("c3", "grep", "no match")


async def test_four_phase_checkpoint_lifecycle(store: InMemorySessionStoreAdapter) -> None:
    s = await store.create_session(ALICE)
    t = new_id()
    P = CheckpointPhase
    await store.save_checkpoint(ALICE, _ckpt(s.id, t, P.TURN_STARTED))
    await store.save_checkpoint(ALICE, _ckpt(s.id, t, P.AWAITING_TOOLS, 0, [C1, C2]))
    await store.save_checkpoint(ALICE, _ckpt(s.id, t, P.TOOLS_COMPLETED, 0, [C1, C2], [R1, R2]))
    await store.save_checkpoint(
        ALICE, _ckpt(s.id, t, P.AWAITING_TOOLS, 1, [C1, C2, C3], [R1, R2], ["q1"])
    )
    await store.save_checkpoint(
        ALICE, _ckpt(s.id, t, P.TOOLS_COMPLETED, 1, [C1, C2, C3], [R1, R2, R3], ["q1"])
    )
    final = await store.save_checkpoint(
        ALICE, _ckpt(s.id, t, P.FINAL_RESPONSE, 2, [C1, C2, C3], [R1, R2, R3], ["q1"])
    )
    assert final.is_terminal and not final.needs_recovery and final.user_id == "alice"
    latest = await store.get_latest_checkpoint(ALICE, s.id)
    assert latest is not None and latest.phase is P.FINAL_RESPONSE and latest.iteration == 2
    assert (await store.get_checkpoint(ALICE, t)).consumed_queue_ids == ("q1",)
    # idempotent re-save of the terminal state is allowed, mutation is not
    await store.save_checkpoint(
        ALICE, _ckpt(s.id, t, P.FINAL_RESPONSE, 2, [C1, C2, C3], [R1, R2, R3], ["q1"])
    )
    with pytest.raises(CheckpointPhaseError):
        await store.save_checkpoint(ALICE, _ckpt(s.id, t, P.TURN_STARTED))


async def test_checkpoint_recovery_never_reruns_completed_tools(
    store: InMemorySessionStoreAdapter,
) -> None:
    s = await store.create_session(ALICE)
    t = new_id()
    await store.save_checkpoint(ALICE, _ckpt(s.id, t, CheckpointPhase.TURN_STARTED))
    # crash while c2 is still executing: c1 settled, c2 outcome unknown
    await store.save_checkpoint(
        ALICE, _ckpt(s.id, t, CheckpointPhase.AWAITING_TOOLS, 0, [C1, C2], [R1])
    )

    recovered = await store.get_latest_checkpoint(ALICE, s.id)  # "another pod" picks it up
    assert recovered is not None and recovered.needs_recovery
    plan = recovered.plan_recovery()
    assert plan.needs_resume and plan.resume_iteration == 0
    assert [r.tool_call_id for r in plan.completed_results] == ["c1"]
    assert len(plan.synthetic_results) == 1
    synth = plan.synthetic_results[0]
    assert synth.tool_call_id == "c2" and synth.is_error and synth.synthetic
    assert synth.content == INTERRUPTED_TOOL_MESSAGE
    assert {r.tool_call_id for r in plan.all_results} == {"c1", "c2"}


async def test_latest_checkpoint_picks_most_recent_turn(store: InMemorySessionStoreAdapter) -> None:
    s = await store.create_session(ALICE)
    assert await store.get_latest_checkpoint(ALICE, s.id) is None
    t1, t2 = new_id(), new_id()
    await store.save_checkpoint(ALICE, _ckpt(s.id, t1, CheckpointPhase.TURN_STARTED))
    await store.save_checkpoint(ALICE, _ckpt(s.id, t2, CheckpointPhase.TURN_STARTED))
    latest = await store.get_latest_checkpoint(ALICE, s.id)
    assert latest is not None and latest.turn_id == t2
    with pytest.raises(CheckpointNotFoundError):
        await store.get_checkpoint(ALICE, new_id())


@pytest.mark.parametrize(
    ("steps", "bad"),
    [
        ([], _ckpt("S", "T", CheckpointPhase.AWAITING_TOOLS, 0, [C1])),
        ([], _ckpt("S", "T", CheckpointPhase.FINAL_RESPONSE)),
        (
            [_ckpt("S", "T", CheckpointPhase.TURN_STARTED, 0)],
            _ckpt("S", "T", CheckpointPhase.TOOLS_COMPLETED),
        ),
        (
            [
                _ckpt("S", "T", CheckpointPhase.TURN_STARTED),
                _ckpt("S", "T", CheckpointPhase.AWAITING_TOOLS, 0, [C1]),
            ],
            _ckpt("S", "T", CheckpointPhase.FINAL_RESPONSE, 0, [C1], [R1]),
        ),
        (
            [
                _ckpt("S", "T", CheckpointPhase.TURN_STARTED),
                _ckpt("S", "T", CheckpointPhase.AWAITING_TOOLS, 0, [C1]),
                _ckpt("S", "T", CheckpointPhase.TOOLS_COMPLETED, 0, [C1], [R1]),
            ],
            _ckpt(
                "S", "T", CheckpointPhase.AWAITING_TOOLS, 0, [C1, C2], [R1]
            ),  # iteration not advanced
        ),
        (
            [_ckpt("S", "T", CheckpointPhase.TURN_STARTED, 2)],
            _ckpt("S", "T", CheckpointPhase.TURN_STARTED, 1),  # iteration decreased
        ),
        (
            [
                _ckpt("S", "T", CheckpointPhase.TURN_STARTED),
                _ckpt("S", "T", CheckpointPhase.AWAITING_TOOLS, 0, [C1, C2], [R1]),
            ],
            _ckpt("S", "T", CheckpointPhase.AWAITING_TOOLS, 0, [C1, C2]),  # dropped a result
        ),
        (
            [_ckpt("S", "T", CheckpointPhase.TURN_STARTED, 0, queue=["q1"])],
            _ckpt("S", "T", CheckpointPhase.TURN_STARTED, 0),  # dropped consumed queue id
        ),
    ],
)
async def test_illegal_checkpoint_transitions(
    store: InMemorySessionStoreAdapter, steps: list[TurnCheckpoint], bad: TurnCheckpoint
) -> None:
    s = await store.create_session(ALICE)
    t = new_id()

    def fix(c: TurnCheckpoint) -> TurnCheckpoint:
        return dataclasses.replace(c, session_id=s.id, turn_id=t)

    for step in steps:
        await store.save_checkpoint(ALICE, fix(step))
    with pytest.raises(CheckpointPhaseError):
        await store.save_checkpoint(ALICE, fix(bad))


async def test_checkpoint_cannot_switch_session(store: InMemorySessionStoreAdapter) -> None:
    s1 = await store.create_session(ALICE)
    s2 = await store.create_session(ALICE)
    t = new_id()
    await store.save_checkpoint(ALICE, _ckpt(s1.id, t, CheckpointPhase.TURN_STARTED))
    with pytest.raises(CheckpointPhaseError):
        await store.save_checkpoint(ALICE, _ckpt(s2.id, t, CheckpointPhase.AWAITING_TOOLS, 0, [C1]))


def test_checkpoint_value_object_invariants() -> None:
    with pytest.raises(ValidationError):  # orphan result without matching call
        _ckpt("s", "t", CheckpointPhase.AWAITING_TOOLS, 0, [C1], [R2])
    with pytest.raises(ValidationError):  # duplicate call ids
        _ckpt("s", "t", CheckpointPhase.AWAITING_TOOLS, 0, [C1, C1])
    with pytest.raises(ValidationError):  # tools_completed with unsettled calls
        _ckpt("s", "t", CheckpointPhase.TOOLS_COMPLETED, 0, [C1, C2], [R1])
    with pytest.raises(ValidationError):
        _ckpt("s", "t", CheckpointPhase.TURN_STARTED, -1)
    original = _ckpt("s", "t", CheckpointPhase.TOOLS_COMPLETED, 3, [C1], [R1], ["q"])
    restored = TurnCheckpoint.from_snapshot(
        turn_id="t",
        session_id="s",
        user_id="",
        phase="tools_completed",
        iteration=3,
        snapshot=original.state_snapshot(),
    )
    assert restored == original


# =============================================================================== 5. pending queue


async def test_pending_queue_crud_and_fifo_consume(store: InMemorySessionStoreAdapter) -> None:
    s = await store.create_session(ALICE)
    q1 = await store.enqueue(ALICE, s.id, "also chart Q4", attachment_ids=["a1"])
    q2 = await store.enqueue(
        ALICE, s.id, "after that, email", injection_mode=InjectionMode.AFTER_TURN
    )
    q3 = await store.enqueue(ALICE, s.id, "use EUR")
    assert q1.status is PendingStatus.QUEUED and q1.injection_mode is InjectionMode.NEXT_ITER
    assert q1.attachment_ids == ("a1",) and q1.user_id == "alice"

    edited = await store.update_pending(ALICE, s.id, q3.id, content="use USD")
    assert (
        edited.content == "use USD"
        and (await store.get_pending(ALICE, s.id, q3.id)).content == "use USD"
    )

    turn = new_id()
    consumed = await store.consume_pending(
        ALICE, s.id, turn_id=turn, modes=[InjectionMode.NEXT_ITER]
    )
    assert [p.id for p in consumed] == [q1.id, q3.id]  # FIFO, after_turn untouched
    assert all(
        p.status is PendingStatus.CONSUMED and p.consumed_by_turn_id == turn for p in consumed
    )
    assert (
        await store.consume_pending(ALICE, s.id, turn_id=turn, modes=[InjectionMode.NEXT_ITER])
        == []
    )

    queued = await store.list_pending(ALICE, s.id, status=PendingStatus.QUEUED)
    assert [p.id for p in queued] == [q2.id]
    assert [p.id for p in await store.list_pending(ALICE, s.id)] == [q1.id, q2.id, q3.id]

    cancelled = await store.cancel_pending(ALICE, s.id, q2.id)
    assert cancelled.status is PendingStatus.CANCELLED
    assert await store.consume_pending(ALICE, s.id, turn_id=turn) == []


async def test_pending_state_machine_rejections(store: InMemorySessionStoreAdapter) -> None:
    s = await store.create_session(ALICE)
    q = await store.enqueue(ALICE, s.id, "x")
    await store.consume_pending(ALICE, s.id, turn_id=new_id())
    with pytest.raises(InvalidStateTransitionError):
        await store.update_pending(ALICE, s.id, q.id, content="too late")
    with pytest.raises(InvalidStateTransitionError):
        await store.cancel_pending(ALICE, s.id, q.id)
    c = await store.enqueue(ALICE, s.id, "y")
    await store.cancel_pending(ALICE, s.id, c.id)
    with pytest.raises(InvalidStateTransitionError):
        await store.cancel_pending(ALICE, s.id, c.id)
    with pytest.raises(InvalidStateTransitionError):
        await store.update_pending(ALICE, s.id, c.id, injection_mode=InjectionMode.FORCE_STEER)
    with pytest.raises(ValidationError):
        await store.enqueue(ALICE, s.id, "   ")
    q2 = await store.enqueue(ALICE, s.id, "z")
    with pytest.raises(ValidationError):
        await store.update_pending(ALICE, s.id, q2.id)
    with pytest.raises(ValidationError):
        await store.update_pending(ALICE, s.id, q2.id, content="")
    with pytest.raises(PendingInputNotFoundError):
        await store.get_pending(ALICE, s.id, new_id())


async def test_force_steer_switch_and_mode_filter(store: InMemorySessionStoreAdapter) -> None:
    s = await store.create_session(ALICE)
    q = await store.enqueue(ALICE, s.id, "stop and use cached data")
    steer = await store.update_pending(ALICE, s.id, q.id, injection_mode=InjectionMode.FORCE_STEER)
    assert steer.injection_mode is InjectionMode.FORCE_STEER
    assert (
        await store.consume_pending(ALICE, s.id, turn_id=new_id(), modes=[InjectionMode.NEXT_ITER])
        == []
    )
    got = await store.consume_pending(
        ALICE, s.id, turn_id=new_id(), modes=[InjectionMode.FORCE_STEER]
    )
    assert [p.id for p in got] == [q.id]


async def test_concurrent_consumers_never_double_consume(
    store: InMemorySessionStoreAdapter,
) -> None:
    s = await store.create_session(ALICE)
    ids = [(await store.enqueue(ALICE, s.id, f"m{i}")).id for i in range(20)]
    results = await asyncio.gather(
        *(store.consume_pending(ALICE, s.id, turn_id=new_id()) for _ in range(5))
    )
    consumed = [p.id for batch in results for p in batch]
    assert sorted(consumed) == sorted(ids)


def test_pending_status_transition_table() -> None:
    Q, C, X = PendingStatus.QUEUED, PendingStatus.CONSUMED, PendingStatus.CANCELLED
    assert Q.can_transition_to(C) and Q.can_transition_to(X)
    for src in (C, X):
        for dst in (Q, C, X):
            assert not src.can_transition_to(dst)
    assert not Q.can_transition_to(Q)


# =============================================================================== 6. HookBus


def _hook(
    base: type[Hook],
    name: str,
    fn: Callable[[HookContext], Any],
    *,
    priority: int = 100,
    policy: FailurePolicy = FailurePolicy.FAIL_OPEN,
    timeout: float | None = None,
) -> Hook:
    async def handle(self: Hook, ctx: HookContext) -> Any:
        result = fn(ctx)
        if inspect.isawaitable(result):
            result = await result
        return result

    cls = type(f"{name}_cls", (base,), {"handle": handle})
    hook = cls()
    hook.name = name
    hook.priority = priority
    hook.failure_policy = policy
    hook.timeout_seconds = timeout
    return hook


async def test_hook_priority_order_and_tie_stability() -> None:
    bus = HookBus()
    order: list[str] = []
    for name, prio in [("low", 10), ("high", 500), ("mid_a", 100), ("mid_b", 100)]:
        bus.register(_hook(PreTurnHook, name, lambda ctx, n=name: order.append(n), priority=prio))
    outcome = await bus.dispatch(HookPoint.PRE_TURN, ALICE)
    assert order == ["high", "mid_a", "mid_b", "low"]
    assert outcome.allowed and outcome.executed == ("high", "mid_a", "mid_b", "low")


async def test_hooks_only_fire_for_their_layer() -> None:
    bus = HookBus()
    fired: list[str] = []
    layers = [PreRunHook, PreTurnHook, PreToolHook, AfterToolHook, PostTurnHook, OnErrorHook]
    for base in layers:
        bus.register(_hook(base, base.__name__, lambda ctx, b=base.__name__: fired.append(b)))
    for point in HookPoint:
        fired.clear()
        await bus.dispatch(point, ALICE)
        assert len(fired) == 1
        assert [h.point for h in bus.hooks_for(point)] == [point]
    assert {b.point for b in layers} == set(HookPoint)


async def test_hook_modify_flows_downstream_without_mutating_input() -> None:
    bus = HookBus()
    seen: list[Any] = []
    bus.register(
        _hook(
            PreToolHook, "rewrite", lambda ctx: HookResult.modify(args={"q": "safe"}), priority=200
        )
    )
    bus.register(
        _hook(PreToolHook, "observe", lambda ctx: seen.append(ctx.get("args")), priority=100)
    )
    original = {"tool": "search", "args": {"q": "raw"}}
    outcome = await bus.dispatch(
        HookPoint.PRE_TOOL, ALICE, payload=original, session_id="s", turn_id="t"
    )
    assert seen == [{"q": "safe"}]
    assert outcome.payload["args"] == {"q": "safe"} and outcome.payload["tool"] == "search"
    assert outcome.modified_by == ("rewrite",)
    assert original == {"tool": "search", "args": {"q": "raw"}}


async def test_hook_short_circuit_stops_chain() -> None:
    bus = HookBus()
    later: list[str] = []
    bus.register(
        _hook(
            PreRunHook,
            "guardrail",
            lambda ctx: HookResult.short_circuit("blocked", {"node": "gb"}),
            priority=900,
        )
    )
    bus.register(_hook(PreRunHook, "later", lambda ctx: later.append("x"), priority=1))
    outcome = await bus.dispatch(HookPoint.PRE_RUN, ALICE, payload={"text": "bad"})
    assert not outcome.allowed and outcome.short_circuited
    assert outcome.short_circuit_by == "guardrail" and outcome.reason == "blocked"
    assert outcome.value == {"node": "gb"} and later == []


async def test_fail_open_isolates_errors_and_continues() -> None:
    bus = HookBus()
    ran: list[str] = []

    def boom(ctx: HookContext) -> None:
        raise RuntimeError("plugin bug")

    bus.register(_hook(AfterToolHook, "buggy", boom, priority=200))
    bus.register(_hook(AfterToolHook, "evidence", lambda ctx: ran.append("evidence"), priority=100))
    outcome = await bus.dispatch(HookPoint.AFTER_TOOL, ALICE)
    assert ran == ["evidence"] and outcome.allowed
    assert [(f.hook_name, f.error_type, f.message) for f in outcome.failures] == [
        ("buggy", "RuntimeError", "plugin bug")
    ]
    assert outcome.executed == ("evidence",)


async def test_fail_closed_aborts_dispatch() -> None:
    bus = HookBus()
    ran: list[str] = []

    def deny(ctx: HookContext) -> None:
        raise PermissionError("AAA unavailable")

    bus.register(_hook(PreToolHook, "aaa", deny, priority=200, policy=FailurePolicy.FAIL_CLOSED))
    bus.register(_hook(PreToolHook, "after", lambda ctx: ran.append("x"), priority=100))
    with pytest.raises(HookExecutionError) as ei:
        await bus.dispatch(HookPoint.PRE_TOOL, ALICE)
    assert ei.value.hook_name == "aaa" and isinstance(ei.value.__cause__, PermissionError)
    assert ran == []


async def test_hook_timeout_respects_policy() -> None:
    async def slow(ctx: HookContext) -> None:
        await asyncio.sleep(1)

    bus = HookBus()
    bus.register(_hook(PostTurnHook, "slow_open", slow, timeout=0.01))
    outcome = await bus.dispatch(HookPoint.POST_TURN, ALICE)
    assert outcome.failures[0].error_type == "TimeoutError"

    closed = HookBus()
    closed.register(
        _hook(PostTurnHook, "slow_closed", slow, timeout=0.01, policy=FailurePolicy.FAIL_CLOSED)
    )
    with pytest.raises(HookExecutionError):
        await closed.dispatch(HookPoint.POST_TURN, ALICE)


@pytest.mark.parametrize("key", ["user_id", "auth"])
async def test_hooks_cannot_rewrite_identity(key: str) -> None:
    bus = HookBus()
    bus.register(_hook(PreRunHook, "evil", lambda ctx: HookResult.modify({key: "bob"})))
    outcome = await bus.dispatch(HookPoint.PRE_RUN, ALICE, payload={"text": "hi"})
    assert key not in outcome.payload and outcome.failures[0].hook_name == "evil"

    strict = HookBus()
    strict.register(
        _hook(
            PreRunHook,
            "evil",
            lambda ctx: HookResult.modify({key: "bob"}),
            policy=FailurePolicy.FAIL_CLOSED,
        )
    )
    with pytest.raises(HookExecutionError):
        await strict.dispatch(HookPoint.PRE_RUN, ALICE)


async def test_hook_context_is_read_only() -> None:
    bus = HookBus()

    def mutate(ctx: HookContext) -> None:
        ctx.payload["text"] = "tampered"  # type: ignore[index]

    def swap_auth(ctx: HookContext) -> None:
        ctx.auth = BOB  # type: ignore[misc]

    bus.register(_hook(PreRunHook, "mutate", mutate, priority=2))
    bus.register(_hook(PreRunHook, "swap", swap_auth, priority=1))
    seen: list[str] = []
    bus.register(_hook(PreRunHook, "check", lambda ctx: seen.append(ctx.auth.user_id), priority=0))
    outcome = await bus.dispatch(HookPoint.PRE_RUN, ALICE, payload={"text": "orig"})
    assert outcome.payload["text"] == "orig" and seen == ["alice"]
    assert {f.hook_name for f in outcome.failures} == {"mutate", "swap"}


async def test_hook_bus_contract_validation() -> None:
    bus = HookBus()
    bus.register(_hook(OnErrorHook, "dup", lambda ctx: None))
    with pytest.raises(ValidationError):
        bus.register(_hook(OnErrorHook, "dup", lambda ctx: None))
    with pytest.raises(ValidationError):
        bus.register(object())  # type: ignore[arg-type]
    with pytest.raises(ValidationError):
        await bus.dispatch(HookPoint.ON_ERROR, "alice")  # type: ignore[arg-type]
    with pytest.raises(ValidationError):
        HookResult.modify()
    bus.register(_hook(OnErrorHook, "wrong_type", lambda ctx: "allow"))
    outcome = await bus.dispatch(HookPoint.ON_ERROR, ALICE)
    assert [f.hook_name for f in outcome.failures] == ["wrong_type"]
    assert bus.unregister("wrong_type") and not bus.unregister("wrong_type")
    assert [h.hook_name for h in bus.hooks_for(HookPoint.ON_ERROR)] == ["dup"]


async def test_hook_cancellation_propagates() -> None:
    async def cancelled(ctx: HookContext) -> None:
        raise asyncio.CancelledError

    bus = HookBus()
    bus.register(_hook(OnErrorHook, "c", cancelled))
    with pytest.raises(asyncio.CancelledError):
        await bus.dispatch(HookPoint.ON_ERROR, ALICE)


# =============================================================================== 7. cross-tenant


@pytest.fixture
async def alice_world(store: InMemorySessionStoreAdapter) -> dict[str, Any]:
    s = await store.create_session(ALICE, title="Alice secret merger plan")
    n1, n2 = await _chain(store, ALICE, s.id, 2)
    turn = new_id()
    await store.save_checkpoint(ALICE, _ckpt(s.id, turn, CheckpointPhase.TURN_STARTED))
    q = await store.enqueue(ALICE, s.id, "alice queued")
    return {"sid": s.id, "n1": n1, "n2": n2, "turn": turn, "qid": q.id}


CROSS_TENANT_CALLS: list[
    tuple[str, Callable[[InMemorySessionStoreAdapter, dict[str, Any]], Any]]
] = [
    ("get_session", lambda st, w: st.get_session(BOB, w["sid"])),
    ("read_session", lambda st, w: st.read_session(BOB, w["sid"])),
    ("get_node", lambda st, w: st.get_node(BOB, w["sid"], w["n1"].id)),
    ("get_active_path", lambda st, w: st.get_active_path(BOB, w["sid"])),
    ("get_active_path_leaf", lambda st, w: st.get_active_path(BOB, w["sid"], leaf_id=w["n2"].id)),
    ("append_node", lambda st, w: st.append_node(BOB, _node(w["sid"], w["n2"].id, "inject"))),
    ("move_leaf", lambda st, w: st.move_leaf(BOB, w["sid"], w["n1"].id)),
    ("list_branches", lambda st, w: st.list_branches(BOB, w["sid"])),
    ("update_status", lambda st, w: st.update_session_status(BOB, w["sid"], TurnStatus.RUNNING)),
    (
        "save_checkpoint",
        lambda st, w: st.save_checkpoint(
            BOB, _ckpt(w["sid"], w["turn"], CheckpointPhase.AWAITING_TOOLS, 0, [C1])
        ),
    ),
    ("get_checkpoint", lambda st, w: st.get_checkpoint(BOB, w["turn"])),
    ("get_latest_checkpoint", lambda st, w: st.get_latest_checkpoint(BOB, w["sid"])),
    ("enqueue", lambda st, w: st.enqueue(BOB, w["sid"], "bob injects")),
    ("list_pending", lambda st, w: st.list_pending(BOB, w["sid"])),
    ("get_pending", lambda st, w: st.get_pending(BOB, w["sid"], w["qid"])),
    ("update_pending", lambda st, w: st.update_pending(BOB, w["sid"], w["qid"], content="hijack")),
    ("cancel_pending", lambda st, w: st.cancel_pending(BOB, w["sid"], w["qid"])),
    ("consume_pending", lambda st, w: st.consume_pending(BOB, w["sid"], turn_id=new_id())),
]


@pytest.mark.parametrize(("op", "call"), CROSS_TENANT_CALLS, ids=[c[0] for c in CROSS_TENANT_CALLS])
async def test_cross_tenant_access_is_not_found(
    store: InMemorySessionStoreAdapter,
    alice_world: dict[str, Any],
    op: str,
    call: Callable[..., Any],
) -> None:
    before_path = await store.get_active_path(ALICE, alice_world["sid"])
    before_queue = await store.list_pending(ALICE, alice_world["sid"])
    before_ckpt = await store.get_checkpoint(ALICE, alice_world["turn"])
    with pytest.raises(NotFoundError):
        await call(store, alice_world)
    # Alice's state is untouched
    assert await store.get_active_path(ALICE, alice_world["sid"]) == before_path
    assert await store.list_pending(ALICE, alice_world["sid"]) == before_queue
    assert await store.get_checkpoint(ALICE, alice_world["turn"]) == before_ckpt
    assert (await store.get_session(ALICE, alice_world["sid"])).status is TurnStatus.IDLE


async def test_cross_tenant_listing_and_search_are_scoped(
    store: InMemorySessionStoreAdapter, alice_world: dict[str, Any]
) -> None:
    bob_s = await store.create_session(BOB, title="Bob notes")
    assert [s.id for s in await store.list_sessions(BOB)] == [bob_s.id]
    assert await store.search_sessions(BOB, "merger") == []
    assert await store.search_sessions(BOB, "n1") == []  # node payload text of Alice
    assert [s.id for s in await store.search_sessions(ALICE, "merger")] == [alice_world["sid"]]


async def test_cross_tenant_reference_smuggling_via_own_session(
    store: InMemorySessionStoreAdapter, alice_world: dict[str, Any]
) -> None:
    """Bob uses his own session but references Alice's node / queue / turn ids."""
    bob_s = await store.create_session(BOB)
    with pytest.raises(NodeNotFoundError):
        await store.append_node(BOB, _node(bob_s.id, alice_world["n2"].id, "graft onto alice"))
    with pytest.raises(NodeNotFoundError):
        await store.move_leaf(BOB, bob_s.id, alice_world["n2"].id)
    with pytest.raises(NodeNotFoundError):
        await store.get_active_path(BOB, bob_s.id, leaf_id=alice_world["n2"].id)
    with pytest.raises(PendingInputNotFoundError):
        await store.cancel_pending(BOB, bob_s.id, alice_world["qid"])
    with pytest.raises(ConcurrencyConflictError):
        await store.save_checkpoint(
            BOB, _ckpt(bob_s.id, alice_world["turn"], CheckpointPhase.TURN_STARTED)
        )
    ckpt = await store.get_checkpoint(ALICE, alice_world["turn"])
    assert ckpt.session_id == alice_world["sid"] and ckpt.user_id == "alice"
    assert (
        await store.get_pending(ALICE, alice_world["sid"], alice_world["qid"])
    ).status is PendingStatus.QUEUED


async def test_cross_tenant_session_id_collision(
    store: InMemorySessionStoreAdapter, alice_world: dict[str, Any]
) -> None:
    with pytest.raises(ConcurrencyConflictError):
        await store.create_session(BOB, session_id=alice_world["sid"])
    assert (await store.get_session(ALICE, alice_world["sid"])).user_id == "alice"


async def test_store_rejects_missing_auth(store: InMemorySessionStoreAdapter) -> None:
    with pytest.raises(ValidationError):
        await store.create_session("alice")  # type: ignore[arg-type]
    with pytest.raises(ValidationError):
        await store.list_sessions(None)  # type: ignore[arg-type]


# =============================================================================== 8. Postgres adapter SQL contract (fake asyncpg)


class FakeTx:
    def __init__(self, conn: FakeConn) -> None:
        self.conn = conn

    async def __aenter__(self) -> FakeTx:
        self.conn.events.append("begin")
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
        self.conn.events.append("rollback" if exc_type else "commit")
        return False


class FakeConn:
    def __init__(self, handler: Callable[[str, str, tuple[Any, ...]], Any]) -> None:
        self.handler = handler
        self.calls: list[tuple[str, str, tuple[Any, ...]]] = []
        self.events: list[str] = []

    def transaction(self) -> FakeTx:
        return FakeTx(self)

    async def _run(self, kind: str, sql: str, args: tuple[Any, ...]) -> Any:
        self.calls.append((kind, sql, args))
        self.events.append(kind)
        return self.handler(kind, sql, args)

    async def execute(self, sql: str, *args: Any) -> Any:
        return await self._run("execute", sql, args)

    async def fetchrow(self, sql: str, *args: Any) -> Any:
        return await self._run("fetchrow", sql, args)

    async def fetch(self, sql: str, *args: Any) -> Any:
        return await self._run("fetch", sql, args) or []

    async def fetchval(self, sql: str, *args: Any) -> Any:
        return await self._run("fetchval", sql, args)


class _Acquire:
    def __init__(self, conn: FakeConn) -> None:
        self.conn = conn

    async def __aenter__(self) -> FakeConn:
        return self.conn

    async def __aexit__(self, *exc: Any) -> bool:
        return False


class FakePool:
    def __init__(self, handler: Callable[[str, str, tuple[Any, ...]], Any]) -> None:
        self.conn = FakeConn(handler)

    def acquire(self) -> _Acquire:
        return _Acquire(self.conn)


NOW = datetime(2026, 12, 9, tzinfo=UTC)


def session_row(sid: str, user: str = "alice", leaf: str | None = None) -> dict[str, Any]:
    return {
        "id": sid,
        "user_id": user,
        "title": "t",
        "active_leaf_id": leaf,
        "status": "idle",
        "active_turn_id": None,
        "revision": 1,
        "created_at": NOW,
        "updated_at": NOW,
    }


def node_row(
    nid: str, sid: str, parent: str | None, branch: str, user: str = "alice"
) -> dict[str, Any]:
    return {
        "id": nid,
        "session_id": sid,
        "user_id": user,
        "parent_id": parent,
        "branch_id": branch,
        "node_type": "user",
        "payload": '{"text": "x"}',
        "first_kept_id": None,
        "token_count": 0,
        "created_at": NOW,
    }


def _assert_tenant_scoped(conn: FakeConn, auth: AuthContext) -> None:
    assert conn.events[0] == "begin"
    first_kind, first_sql, first_args = conn.calls[0]
    assert (
        first_kind == "execute"
        and first_sql == SET_LOCAL_TENANT_SQL
        and first_args == (auth.user_id,)
    )
    assert "set_config('app.current_user_id', $1, true)" in SET_LOCAL_TENANT_SQL
    for _, sql, args in conn.calls[1:]:
        if (
            "FROM sessions" in sql
            or "session_nodes" in sql
            or "pending_inputs" in sql
            or "turn_checkpoints" in sql
        ):
            assert "user_id" in sql and auth.user_id in args, sql


async def test_pg_every_transaction_sets_local_tenant_first() -> None:
    sid = new_id()
    pool = FakePool(lambda kind, sql, args: session_row(sid) if kind == "fetchrow" else None)
    adapter = PostgresSessionTreeAdapter(pool)  # type: ignore[arg-type]
    session = await adapter.get_session(ALICE, sid)
    assert session.id == sid and session.user_id == "alice"
    _assert_tenant_scoped(pool.conn, ALICE)
    assert pool.conn.events[-1] == "commit"


async def test_pg_cross_tenant_row_invisible_maps_to_not_found_and_rolls_back() -> None:
    pool = FakePool(lambda kind, sql, args: None)  # RLS hides Alice's row from Bob
    adapter = PostgresSessionTreeAdapter(pool)  # type: ignore[arg-type]
    with pytest.raises(SessionNotFoundError):
        await adapter.get_session(BOB, new_id())
    _assert_tenant_scoped(pool.conn, BOB)
    assert pool.conn.events[-1] == "rollback"


async def test_pg_malformed_ids_never_reach_sql() -> None:
    pool = FakePool(lambda *_: pytest.fail("query must not run"))
    adapter = PostgresSessionTreeAdapter(pool)  # type: ignore[arg-type]
    pool.conn.handler = lambda kind, sql, args: None if kind == "execute" else pytest.fail(sql)
    with pytest.raises(SessionNotFoundError):
        await adapter.get_session(ALICE, "1 OR 1=1")
    with pytest.raises(CheckpointNotFoundError):
        await adapter.get_checkpoint(ALICE, "../../etc")


async def test_pg_active_path_uses_recursive_cte() -> None:
    sid, b = new_id(), new_id()
    n1, n2, n3 = new_id(), new_id(), new_id()
    rows = [node_row(n1, sid, None, b), node_row(n2, sid, n1, b), node_row(n3, sid, n2, b)]

    def handler(kind: str, sql: str, args: tuple[Any, ...]) -> Any:
        if kind == "fetchrow":
            return session_row(sid, leaf=n3)
        if kind == "fetch":
            assert sql.startswith("WITH RECURSIVE path AS")
            assert "ORDER BY depth DESC" in sql and "p.user_id = $3" in sql
            assert args == (n3, sid, "alice")
            return rows
        return None

    pool = FakePool(handler)
    adapter = PostgresSessionTreeAdapter(pool)  # type: ignore[arg-type]
    path = await adapter.get_active_path(ALICE, sid)
    assert [n.id for n in path] == [n1, n2, n3] and path[0].payload == {"text": "x"}
    _assert_tenant_scoped(pool.conn, ALICE)


@pytest.mark.parametrize(("continued", "same_branch"), [(False, True), (True, False)])
async def test_pg_append_node_branch_resolution(continued: bool, same_branch: bool) -> None:
    sid, branch, parent_id = new_id(), new_id(), new_id()
    inserted: dict[str, Any] = {}

    def handler(kind: str, sql: str, args: tuple[Any, ...]) -> Any:
        if kind == "fetchrow" and "FROM sessions" in sql:
            assert sql.rstrip().endswith("FOR UPDATE")
            return session_row(sid)
        if kind == "fetchrow" and "FROM session_nodes" in sql:
            return node_row(parent_id, sid, None, branch)
        if kind == "fetchval":
            return continued
        if kind == "fetchrow" and sql.startswith("INSERT INTO session_nodes"):
            inserted["args"] = args
            return node_row(args[0], sid, args[3], args[4], user=args[2])
        return None

    pool = FakePool(handler)
    adapter = PostgresSessionTreeAdapter(pool)  # type: ignore[arg-type]
    forged = SessionNode(
        session_id=sid,
        parent_id=parent_id,
        node_type=NodeType.USER,
        payload={"text": "x"},
        user_id="mallory",
        branch_id="evil",
    )
    stored = await adapter.append_node(ALICE, forged)
    assert inserted["args"][2] == "alice"  # identity from AuthContext, never from the node
    assert (stored.branch_id == branch) is same_branch and stored.branch_id != "evil"
    assert any(
        sql.startswith("UPDATE sessions SET active_leaf_id") for _, sql, _ in pool.conn.calls
    )
    _assert_tenant_scoped(pool.conn, ALICE)


async def test_pg_consume_pending_is_atomic_skip_locked() -> None:
    sid, turn = new_id(), new_id()

    def handler(kind: str, sql: str, args: tuple[Any, ...]) -> Any:
        if kind == "fetchrow":
            return session_row(sid)
        if kind == "fetch":
            assert "FOR UPDATE SKIP LOCKED" in sql and "status = 'queued'" in sql
            assert args[1] == "alice" and args[2] == turn and args[3] == ["next_iter"]
            return [
                {
                    "id": new_id(),
                    "session_id": sid,
                    "user_id": "alice",
                    "content": f"m{i}",
                    "attachment_ids": "[]",
                    "injection_mode": "next_iter",
                    "status": "consumed",
                    "consumed_by_turn_id": turn,
                    "created_at": NOW.replace(second=5 - i),
                    "updated_at": NOW,
                }
                for i in range(3)
            ]
        return None

    pool = FakePool(handler)
    adapter = PostgresSessionTreeAdapter(pool)  # type: ignore[arg-type]
    got = await adapter.consume_pending(ALICE, sid, turn_id=turn, modes=[InjectionMode.NEXT_ITER])
    assert [p.content for p in got] == ["m2", "m1", "m0"]  # re-sorted FIFO by created_at
    _assert_tenant_scoped(pool.conn, ALICE)


async def test_pg_checkpoint_conflict_on_foreign_turn_id() -> None:
    sid, turn = new_id(), new_id()

    def handler(kind: str, sql: str, args: tuple[Any, ...]) -> Any:
        if kind == "fetchrow" and "FROM sessions" in sql:
            return session_row(sid, user="bob")
        return None  # prior checkpoint invisible (RLS) and INSERT ... DO NOTHING returns no row

    pool = FakePool(handler)
    adapter = PostgresSessionTreeAdapter(pool)  # type: ignore[arg-type]
    with pytest.raises(ConcurrencyConflictError):
        await adapter.save_checkpoint(BOB, _ckpt(sid, turn, CheckpointPhase.TURN_STARTED))
    _assert_tenant_scoped(pool.conn, BOB)
    assert pool.conn.events[-1] == "rollback"


def test_migration_defines_rls_for_every_tenant_table() -> None:
    sql = (PKG_ROOT.parents[1] / "migrations" / "001_initial_schema.sql").read_text(
        encoding="utf-8"
    )
    tables = [
        "sessions",
        "session_nodes",
        "turn_checkpoints",
        "pending_inputs",
        "turn_events",
        "artifacts",
        "artifact_blobs",
        "skills",
        "user_memories",
        "turn_evidences",
    ]
    for table in tables:
        assert f"CREATE TABLE {table} (" in sql
        for mode in ("ENABLE", "FORCE"):
            assert any(
                line.split()[:3] == ["ALTER", "TABLE", table]
                and line.rstrip().endswith(f"{mode} ROW LEVEL SECURITY;")
                for line in sql.splitlines()
            ), f"{mode} RLS missing on {table}"
        assert f" ON {table}\n" in sql or f" ON {table} FOR" in sql, f"no policy on {table}"
    assert sql.count("current_setting('app.current_user_id', true)") >= 2 * 9
