"""Root-fork editing: the very first user message of a session can be edited.

``fork_from_root=True`` starts a new root node (``parent_id=None``) on a fresh branch
instead of appending to the active leaf; the original tree stays intact and remains
reachable through ``move_leaf`` (branch switch). Artifacts stay branch-scoped.
"""

from __future__ import annotations

import pydantic
import pytest
from test_m2_application_and_tools import ALICE, BOB, calls, make_world, roles, say

from agent_harness.adapters.inbound.fastapi_sse import RunTurnRequest
from agent_harness.application.orchestrator import TurnOutcome
from agent_harness.application.turn_service import TurnService
from agent_harness.domain import NodeType
from agent_harness.domain.errors import ValidationError
from agent_harness.domain.session import derive_branches
from agent_harness.ports.inbound import RunTurnCommand


def _texts(path) -> list[str]:
    return [str(n.payload.get("text", "")) for n in path]


async def _branches(w, sid: str):
    """The test fake's ``list_branches`` is a stub: derive them like the real stores."""
    session = await w.store.get_session(ALICE, sid)
    nodes = [n for n in w.store.nodes.values() if n.session_id == sid]
    return derive_branches(nodes, session.active_leaf_id)


async def test_fork_from_root_starts_a_new_root_branch() -> None:
    w = make_world([say("a1"), say("a1-edited")])
    s = await w.store.create_session(ALICE)
    await w.orch.run_turn(ALICE, s.id, "original question")
    original_path = await w.store.get_active_path(ALICE, s.id)
    original_root = original_path[0]
    assert original_root.parent_id is None

    r = await w.orch.run_turn(ALICE, s.id, "edited question", fork_from_root=True)
    assert r.outcome is TurnOutcome.COMPLETED and r.final_text == "a1-edited"

    # the LLM never sees the original conversation on the forked branch
    msgs = roles(w.llm.requests[1])
    assert ("user", "edited question") in msgs
    assert ("user", "original question") not in msgs and ("assistant", "a1") not in msgs

    new_path = await w.store.get_active_path(ALICE, s.id)
    new_root = new_path[0]
    assert new_root.node_type is NodeType.USER and new_root.parent_id is None
    assert new_root.payload["text"] == "edited question"
    assert new_root.branch_id != original_root.branch_id
    assert {n.branch_id for n in new_path} == {new_root.branch_id}

    branches = await _branches(w, s.id)
    assert len(branches) == 2
    assert all(b.fork_node_id is None for b in branches)
    assert [b.is_active for b in branches] == [False, True]

    # switching back restores the original first message and its whole conversation
    old = next(b for b in branches if b.branch_id == original_root.branch_id)
    await w.store.move_leaf(ALICE, s.id, old.leaf_node_id)
    restored = await w.store.get_active_path(ALICE, s.id)
    assert [n.id for n in restored] == [n.id for n in original_path]
    assert _texts(restored)[0] == "original question" and _texts(restored)[-1] == "a1"


async def test_follow_up_after_root_fork_appends_to_the_new_branch() -> None:
    w = make_world([say("a1"), say("a1-edited"), say("a2")])
    s = await w.store.create_session(ALICE)
    await w.orch.run_turn(ALICE, s.id, "q1")
    await w.orch.run_turn(ALICE, s.id, "q1 edited", fork_from_root=True)
    await w.orch.run_turn(ALICE, s.id, "q2")  # normal message: append to the active leaf
    path = await w.store.get_active_path(ALICE, s.id)
    assert _texts(path) == ["q1 edited", "a1-edited", "q2", "a2"]
    assert len({n.branch_id for n in path}) == 1
    assert len(await _branches(w, s.id)) == 2
    msgs = roles(w.llm.requests[2])
    assert ("user", "q1") not in msgs and ("assistant", "a1-edited") in msgs


async def test_root_fork_artifacts_are_branch_isolated() -> None:
    w = make_world(
        [
            calls(("w1", "write_file", {"path": "/notes.md", "content": "branch one\n"})),
            say("saved"),
            calls(("r1", "read_file", {"path": "/notes.md"})),
            say("nothing there"),
        ]
    )
    s = await w.store.create_session(ALICE)
    await w.orch.run_turn(ALICE, s.id, "write a note")
    await w.orch.run_turn(ALICE, s.id, "read the note", fork_from_root=True)
    read = next(
        n
        for n in w.store.nodes.values()
        if n.node_type is NodeType.TOOL_RESULT and n.payload.get("tool_call_id") == "r1"
    )
    assert "branch one" not in read.payload["content"]
    assert "not found" in read.payload["content"].lower()


async def test_fork_from_root_rejects_explicit_parent() -> None:
    w = make_world([say("a1")])
    s = await w.store.create_session(ALICE)
    await w.orch.run_turn(ALICE, s.id, "q1")
    root = (await w.store.get_active_path(ALICE, s.id))[0]
    with pytest.raises(ValidationError):
        await w.orch.run_turn(ALICE, s.id, "x", parent_node_id=root.id, fork_from_root=True)


async def test_turn_service_forwards_fork_from_root() -> None:
    w = make_world([say("a1"), say("a1-edited")])
    s = await w.store.create_session(ALICE)
    svc = TurnService(w.orch, w.store, w.queue, w.bus)
    first = await svc.start_turn(ALICE, RunTurnCommand(session_id=s.id, content="q1"))
    await svc.wait(ALICE, first.turn_id, timeout_seconds=5)
    edit = await svc.start_turn(
        ALICE, RunTurnCommand(session_id=s.id, content="q1 edited", fork_from_root=True)
    )
    await svc.wait(ALICE, edit.turn_id, timeout_seconds=5)
    path = await w.store.get_active_path(ALICE, s.id)
    assert path[0].parent_id is None and _texts(path) == ["q1 edited", "a1-edited"]
    assert len(await _branches(w, s.id)) == 2
    with pytest.raises(ValidationError):
        await svc.start_turn(
            ALICE,
            RunTurnCommand(
                session_id=s.id, content="x", parent_node_id=path[0].id, fork_from_root=True
            ),
        )


async def test_root_fork_is_tenant_isolated() -> None:
    w = make_world([say("a1")])
    s = await w.store.create_session(ALICE)
    await w.orch.run_turn(ALICE, s.id, "alice secret")
    with pytest.raises(Exception) as exc:  # noqa: PT011 - any not-found/denied error is fine
        await w.orch.run_turn(BOB, s.id, "hijack", fork_from_root=True)
    assert "hijack" not in str(exc.value)
    path = await w.store.get_active_path(ALICE, s.id)
    assert _texts(path) == ["alice secret", "a1"]
    assert len(await _branches(w, s.id)) == 1


def test_run_turn_request_fork_from_root_contract() -> None:
    assert RunTurnRequest(session_id="s1", user_message="hi").fork_from_root is False
    body = RunTurnRequest(session_id="s1", user_message="hi", fork_from_root=True)
    assert body.fork_from_root is True and body.parent_node_id is None
    with pytest.raises(pydantic.ValidationError):
        RunTurnRequest(session_id="s1", user_message="hi", parent_node_id="n1", fork_from_root=True)
