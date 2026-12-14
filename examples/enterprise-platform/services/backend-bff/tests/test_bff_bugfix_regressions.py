"""Regression tests for the BFF side of the v0.2.1 bug-fix batch.

* #1  ``REALTIME_BUS_MODE=postgres`` builds ``PostgresBusAdapter`` without ``TypeError``.
* #6  3-way HITL ``decision`` forwarded end-to-end; ``POST /cancel`` unblocks ``WAITING_HITL``.
* #8  Branch switch refused (409) while a turn waits on the user.
* #14 In-process mode: ``/me`` lists chart skills and ``client_options`` drive the TurnPlan.
* #15 History keeps long assistant text intact; only tool output is clipped.
* Root-fork: the very first user message can be edited (new root branch, ``< 1 / 2 >``).
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
from backend_bff.app import MAX_UI_TEXT_CHARS, HitlBody
from backend_bff.demo_agent import agent_result_rule, hitl_rule
from backend_bff.dispatcher import HITL_PATH, RUN_TURN_PATH, HttpMainAgentDispatcher, TurnRequest
from backend_bff.runtime import BffSettings, build_postgres_runtime
from test_backend_bff import ALICE, BOB, Harness, _close, _make, _mock_main_agent

from agent_harness.adapters.outbound.pg_bus import PostgresBusAdapter
from agent_harness.adapters.outbound.pydantic_ai_llm import MockLLMAdapter
from agent_harness.domain.auth import AuthContext
from agent_harness.domain.session import NodeType, SessionNode

# =============================================================================== fixtures


@pytest.fixture
async def h() -> AsyncIterator[Harness]:
    harness = await _make()
    yield harness
    await _close(harness)


async def _waiting_hitl(h: Harness) -> tuple[str, str]:
    sid = await h.session()
    turn_id = await h.send(sid, "Please confirm the report format first")
    await h.dispatcher.wait_idle(sid)
    detail = (await h.client.get(f"/api/v1/sessions/{sid}", headers=ALICE)).json()
    assert detail["status"] == "waiting_hitl" and detail["active_turn_id"] == turn_id
    return sid, turn_id


def _done(events: list[dict[str, Any]], turn_id: str) -> dict[str, Any]:
    done = [e for e in events if e["event_type"] == "done" and e["turn_id"] == turn_id]
    return done[-1]["payload"]


async def _outcome(h: Harness, sid: str, turn_id: str) -> str:
    events = await h.events(sid, turn_id=turn_id)
    await h.dispatcher.wait_idle(sid)
    return _done(events, turn_id)["outcome"]


# =============================================================================== #1 pg bus


class _StubPool:
    def __init__(self) -> None:
        self.closed = False

    async def close(self) -> None:
        self.closed = True


@pytest.mark.parametrize(
    "env",
    [
        {"REALTIME_BUS_MODE": "postgres", "REDIS_URL": "redis://redis:6379/0"},
        {"REALTIME_BUS_MODE": "redis"},  # REDIS_URL unset -> PostgreSQL fallback
    ],
)
async def test_bug1_postgres_bus_mode_builds_runtime(monkeypatch, env) -> None:
    import asyncpg

    pool = _StubPool()

    async def fake_create_pool(dsn: str, **kwargs: Any) -> _StubPool:
        assert dsn == "postgresql://app@db/enterprise_chat"
        return pool

    monkeypatch.setattr(asyncpg, "create_pool", fake_create_pool)
    monkeypatch.delenv("REDIS_URL", raising=False)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    settings = BffSettings(
        storage="postgres",
        database_url="postgresql://app@db/enterprise_chat",
        redis_url=env.get("REDIS_URL", ""),
        minio_endpoint="minio:9000",
        minio_access_key="k",
        minio_secret_key="s",
    )
    runtime = await build_postgres_runtime(settings)  # used to raise TypeError
    try:
        assert isinstance(runtime.bus, PostgresBusAdapter)
        assert runtime.bus._pool is pool
    finally:
        await runtime.aclose()
    assert pool.closed


# =============================================================================== #6 HITL


@pytest.mark.parametrize("decision", ["approve", "reject", "cancel", None])
def test_bug6_hitl_body_accepts_optional_decision(decision) -> None:
    body = HitlBody.model_validate({"answer": "x", "decision": decision})
    assert body.decision == decision
    assert HitlBody.model_validate({"choice": "Detailed table"}).decision is None


def test_bug6_hitl_body_rejects_unknown_decision() -> None:
    with pytest.raises(ValueError):
        HitlBody.model_validate({"answer": "x", "decision": "maybe"})


async def test_bug6_explicit_cancel_decision_cancels_even_with_long_answer(h: Harness) -> None:
    sid, turn_id = await _waiting_hitl(h)
    r = await h.client.post(
        f"/api/v1/sessions/{sid}/hitl/{turn_id}",
        headers=ALICE,
        json={"answer": "Detailed table please, and make it thorough", "decision": "cancel"},
    )
    assert r.status_code == 202, r.text
    assert await _outcome(h, sid, turn_id) == "cancelled"
    detail = (await h.client.get(f"/api/v1/sessions/{sid}", headers=ALICE)).json()
    assert detail["status"] == "idle"


async def test_bug6_decision_alone_needs_no_answer_text(h: Harness) -> None:
    sid, turn_id = await _waiting_hitl(h)
    r = await h.client.post(
        f"/api/v1/sessions/{sid}/hitl/{turn_id}", headers=ALICE, json={"decision": "cancel"}
    )
    assert r.status_code == 202, r.text
    assert await _outcome(h, sid, turn_id) == "cancelled"


async def test_bug6_answer_without_decision_still_approves(h: Harness) -> None:
    sid, turn_id = await _waiting_hitl(h)
    r = await h.client.post(
        f"/api/v1/sessions/{sid}/hitl/{turn_id}", headers=ALICE, json={"answer": "Chart deck"}
    )
    assert r.status_code == 202
    assert await _outcome(h, sid, turn_id) == "completed"
    r = await h.client.post(f"/api/v1/sessions/{sid}/hitl/{turn_id}", headers=ALICE, json={})
    assert r.status_code == 422  # neither answer nor decision
    r = await h.client.post(
        f"/api/v1/sessions/{sid}/hitl/{turn_id}", headers=ALICE, json={"answer": "again"}
    )
    assert r.status_code == 409  # no longer waiting


async def test_bug6_cancel_endpoint_unblocks_waiting_hitl(h: Harness) -> None:
    sid, turn_id = await _waiting_hitl(h)
    r = await h.client.post(f"/api/v1/sessions/{sid}/cancel", headers=BOB)
    assert r.status_code == 404  # tenant isolation still enforced
    r = await h.client.post(f"/api/v1/sessions/{sid}/cancel", headers=ALICE)
    assert r.status_code == 202
    assert r.json() == {"session_id": sid, "turn_id": turn_id, "signalled": True}
    assert await _outcome(h, sid, turn_id) == "cancelled"
    detail = (await h.client.get(f"/api/v1/sessions/{sid}", headers=ALICE)).json()
    assert detail["status"] == "idle" and detail["active_turn_id"] is None
    # the session is usable again
    turn2 = await h.send(sid, "hello again")
    assert await _outcome(h, sid, turn2) == "completed"


async def test_bug6_cancel_endpoint_on_idle_session_is_a_noop(h: Harness) -> None:
    sid = await h.session()
    r = await h.client.post(f"/api/v1/sessions/{sid}/cancel", headers=ALICE)
    assert r.status_code == 202 and r.json()["signalled"] is False


async def test_bug6_http_dispatcher_forwards_decision_only_when_set() -> None:
    log: list[httpx.Request] = []
    dispatcher = HttpMainAgentDispatcher("http://main-agent:8080", client=_mock_main_agent(log))
    auth = AuthContext(user_id="alice", sso_token="token-alice")
    await dispatcher.dispatch_hitl(auth, "s1", "t1", "go", decision="cancel")
    await dispatcher.dispatch_hitl(auth, "s1", "t1", "go")
    assert [r.url.path for r in log] == [HITL_PATH, HITL_PATH]
    assert json.loads(log[0].content) == {
        "session_id": "s1",
        "turn_id": "t1",
        "answer": "go",
        "decision": "cancel",
    }
    assert "decision" not in json.loads(log[1].content)  # older Main Agents forbid extras
    await dispatcher.aclose()


# =============================================================================== #8 branch switch


async def test_bug8_branch_switch_refused_while_waiting_hitl(h: Harness) -> None:
    sid, _ = await _waiting_hitl(h)
    tree = await h.tree(sid)
    branch_id = tree["active_path"][0]["branch_id"]
    leaf_before = (await h.client.get(f"/api/v1/sessions/{sid}", headers=ALICE)).json()
    r = await h.client.post(f"/api/v1/sessions/{sid}/branches/{branch_id}/switch", headers=ALICE)
    assert r.status_code == 409
    assert "waiting_hitl" in r.json()["detail"]
    leaf_after = (await h.client.get(f"/api/v1/sessions/{sid}", headers=ALICE)).json()
    assert leaf_after["active_leaf_id"] == leaf_before["active_leaf_id"]


# =============================================================================== #14 in-process parity


async def test_bug14_me_lists_chart_skills_in_inprocess_mode(h: Harness) -> None:
    me = (await h.client.get("/api/v1/me", headers=ALICE)).json()
    assert me["dispatch_mode"] == "inprocess"
    assert {"ag-chart", "ag-grid"} <= set(me["capabilities"]["skills"])
    carol = await h.client.get("/api/v1/me", headers={"Authorization": "Bearer token-carol"})
    skills = set(carol.json()["capabilities"]["skills"])
    assert "ag-grid" in skills and "ag-chart" not in skills  # same grants as the Main Agent


async def test_bug14_inprocess_client_options_apply_the_turn_plan() -> None:
    llm = MockLLMAdapter(rules=(agent_result_rule, hitl_rule), record_requests=True)
    h = await _make(llm)
    try:
        sid = await h.session()
        turn_id = await h.send(sid, "hi", client_options={"tkms_spaces": [], "mode": "chat_only"})
        events = await h.events(sid, turn_id=turn_id)
        await h.dispatcher.wait_idle(sid)
        done = _done(events, turn_id)
        plan = done["turn_plan"]
        assert "search_tkms" in plan["disabled_tools"]
        assert plan["max_iterations"] == 1 and plan["first_iter_tool_choice"] == "none"
        request = llm.requests[-1]
        names = {t.get("name") for t in request.tools}
        assert "search_tkms" not in names and request.tool_choice == "none"

        plain = await h.send(sid, "again")  # no options -> no plan
        events = await h.events(sid, turn_id=plain)
        await h.dispatcher.wait_idle(sid)
        assert "turn_plan" not in _done(events, plain)
    finally:
        await _close(h)


# =============================================================================== #15 history clipping


async def test_bug15_history_keeps_long_assistant_text_and_clips_tool_output(h: Harness) -> None:
    sid = await h.session()
    rt = h.state.runtime
    auth = AuthContext(user_id="alice", sso_token="token-alice")
    fence = "```ag-chart\n" + json.dumps({"data": ["x" * 12_000]}) + "\n```"
    assert len(fence) > 12_000 > MAX_UI_TEXT_CHARS
    user = await rt.sessions.append_node(
        auth, SessionNode(session_id=sid, node_type=NodeType.USER, payload={"text": "u" * 12_000})
    )
    assistant = await rt.sessions.append_node(
        auth,
        SessionNode(
            session_id=sid,
            node_type=NodeType.ASSISTANT,
            parent_id=user.id,
            payload={"text": fence, "tool_calls": [{"tool_call_id": "c1", "tool_name": "exec"}]},
        ),
    )
    await rt.sessions.append_node(
        auth,
        SessionNode(
            session_id=sid,
            node_type=NodeType.TOOL_RESULT,
            parent_id=assistant.id,
            payload={"tool_call_id": "c1", "tool_name": "exec", "content": "y" * 12_000},
        ),
    )
    path = (await h.tree(sid))["active_path"]
    by_type = {n["node_type"]: n["payload"] for n in path}
    assert by_type["assistant"]["text"] == fence  # closing fence intact
    assert by_type["assistant"]["text"].endswith("\n```")
    assert by_type["user"]["text"] == "u" * 12_000
    content = by_type["tool_result"]["content"]
    assert content.startswith("y" * MAX_UI_TEXT_CHARS) and content.endswith("…[truncated]")
    assert len(content) < 12_000


# =============================================================================== root-fork edit


async def _edit(h: Harness, sid: str, node_id: str, content: str) -> dict[str, Any]:
    r = await h.client.post(
        f"/api/v1/sessions/{sid}/edit", headers=ALICE, json={"node_id": node_id, "content": content}
    )
    assert r.status_code == 202, r.text  # not 409: the first message is editable
    body = r.json()
    await h.events(sid, turn_id=body["turn_id"])
    await h.dispatcher.wait_idle(sid)
    return body


async def test_root_fork_edit_first_message_creates_sibling_root_branch(h: Harness) -> None:
    sid = await h.session()
    await h.turn(sid, "first (original)")
    await h.turn(sid, "second (original)")
    original = (await h.tree(sid))["active_path"]
    first = original[0]
    assert first["parent_id"] is None and first["payload"]["text"] == "first (original)"

    body = await _edit(h, sid, first["id"], "first (edited)")
    assert body["parent_node_id"] is None and body["fork_from_root"] is True

    tree = await h.tree(sid)
    assert len(tree["branches"]) == 2
    assert all(b["fork_node_id"] is None for b in tree["branches"])
    path = tree["active_path"]
    edited = path[0]
    assert edited["payload"]["text"] == "first (edited)"
    assert edited["parent_id"] is None and edited["branch_id"] != first["branch_id"]
    assert [s["node_id"] for s in edited["siblings"]] == [first["id"], edited["id"]]
    assert len(edited["siblings"]) == 2 and edited["sibling_index"] == 1
    # the new branch starts clean: none of the original conversation is on it
    assert [n["payload"].get("text") for n in path] == [
        "first (edited)",
        "Mock answer: first (edited)",
    ]
    assert {n["branch_id"] for n in path} == {edited["branch_id"]}

    # switching back restores the original first message and its entire conversation
    r = await h.client.post(
        f"/api/v1/sessions/{sid}/branches/{first['branch_id']}/switch", headers=ALICE
    )
    assert r.status_code == 200, r.text
    back = r.json()
    assert [n["id"] for n in back["active_path"]] == [n["id"] for n in original]
    assert back["active_path"][0]["payload"]["text"] == "first (original)"
    assert back["active_path"][1]["payload"]["text"] == "Mock answer: first (original)"
    assert back["active_path"][0]["sibling_index"] == 0
    assert len(back["active_path"][0]["siblings"]) == 2
    assert sum(b["is_active"] for b in back["branches"]) == 1

    # ... and forward again
    r = await h.client.post(
        f"/api/v1/sessions/{sid}/branches/{edited['branch_id']}/switch", headers=ALICE
    )
    assert r.json()["active_path"][0]["payload"]["text"] == "first (edited)"


async def test_root_fork_follow_up_stays_on_new_branch_and_can_fork_again(h: Harness) -> None:
    sid = await h.session()
    await h.turn(sid, "v1")
    root = (await h.tree(sid))["active_path"][0]
    await _edit(h, sid, root["id"], "v2")
    await h.turn(sid, "follow-up")
    path = (await h.tree(sid))["active_path"]
    assert [n["payload"]["text"] for n in path if n["node_type"] == "user"] == ["v2", "follow-up"]
    assert len({n["branch_id"] for n in path}) == 1

    # editing the (new) first message again yields a third root sibling
    await _edit(h, sid, path[0]["id"], "v3")
    tree = await h.tree(sid)
    assert len(tree["branches"]) == 3
    head = tree["active_path"][0]
    assert head["payload"]["text"] == "v3"
    assert len(head["siblings"]) == 3 and head["sibling_index"] == 2


async def test_root_fork_edit_is_tenant_isolated(h: Harness) -> None:
    sid = await h.session()
    await h.turn(sid, "alice only")
    root = (await h.tree(sid))["active_path"][0]
    r = await h.client.post(
        f"/api/v1/sessions/{sid}/edit", headers=BOB, json={"node_id": root["id"], "content": "x"}
    )
    assert r.status_code == 404
    tree = await h.tree(sid)
    assert len(tree["branches"]) == 1
    assert tree["active_path"][0]["payload"]["text"] == "alice only"


async def test_root_fork_http_dispatcher_forwards_flag_only_when_set() -> None:
    log: list[httpx.Request] = []
    dispatcher = HttpMainAgentDispatcher("http://main-agent:8080", client=_mock_main_agent(log))
    auth = AuthContext(user_id="alice", sso_token="token-alice")
    await dispatcher.dispatch_turn(auth, TurnRequest("s1", "edited", fork_from_root=True))
    await dispatcher.dispatch_turn(auth, TurnRequest("s1", "plain"))
    assert all(req.url.path == RUN_TURN_PATH for req in log)
    forked, plain = (json.loads(req.content) for req in log)
    assert forked["fork_from_root"] is True and forked["parent_node_id"] is None
    assert "fork_from_root" not in plain  # older Main Agents forbid unknown keys
    assert "user_id" not in forked
    await dispatcher.aclose()
