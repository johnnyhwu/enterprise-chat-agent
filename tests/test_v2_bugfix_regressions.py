"""Regression tests for the v0.2.1 harness bug-fix batch.

Each section names the bug it pins down:

* #3  Pre-LLM pruning must not leave a permanent Read-Dedup lockout.
* #4  ``apply_patch`` fuzzy matching keeps mid-line whitespace after the match.
* #5  ``tool_choice="required"`` is never forwarded with an empty tool list.
* #6  Explicit 3-way HITL ``decision`` is authoritative; cancel unblocks ``WAITING_HITL``.
* #11 Length continuations persist the *last* call's ``prompt_tokens`` (anchor), bill all.
* #12 ``resume_turn`` from a ``TURN_STARTED`` checkpoint runs iteration 0.
* #13 ``HookBus`` half-open circuit lets exactly one probe through.
* #17 ``RedisBusAdapter.subscribe_control`` closes its pubsub even if unsubscribe fails.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pydantic
import pytest
from test_m2_adapters import FakePubSub, FakeRedis
from test_m2_application_and_tools import ALICE, calls, make_world, say
from test_v2_context_and_tools import fs_world
from test_v2_llm_resilience import _model, _req
from test_v2_turn_plan import ALICE as PLAN_ALICE
from test_v2_turn_plan import _gated_world, plan_world, run

from agent_harness.adapters.inbound.fastapi_sse import HitlAnswerRequest
from agent_harness.adapters.outbound.pydantic_ai_llm import PydanticAIModelAdapter
from agent_harness.adapters.outbound.redis_bus import RedisBusAdapter
from agent_harness.application.context_assembler import PRUNED_KEY, reported_usage
from agent_harness.application.hook_bus import (
    CIRCUIT_OPEN_ERROR,
    HookBus,
    HookContext,
    HookPoint,
    PreToolHook,
)
from agent_harness.application.orchestrator import TURN_PLAN_KEY, TurnOutcome
from agent_harness.application.tool_dispatcher import ReadDedupIndex, sha256_text
from agent_harness.application.turn_service import TurnService
from agent_harness.domain import (
    CheckpointPhase,
    ControlSignalType,
    NodeType,
    SessionNode,
    StreamEventType,
    TurnCheckpoint,
    TurnStatus,
)
from agent_harness.domain.llm import FinishReason, LLMStreamDelta, LLMUsage
from agent_harness.domain.turn_plan import TurnPlan

DATA = b"a,b\n1,2\n"


def _tool_results(w) -> dict[str, str]:
    return {
        n.payload["tool_call_id"]: n.payload["content"]
        for n in w.store.nodes.values()
        if n.node_type is NodeType.TOOL_RESULT
    }


# =============================================================================== #3 read-dedup


def test_bug3_dedup_index_skips_pruned_tool_results() -> None:
    node = SessionNode(
        session_id="s",
        node_type=NodeType.TOOL_RESULT,
        payload={
            "tool_call_id": "r1",
            "content": "a,b\n",
            "metadata": {
                "dedup_key": "k",
                "content_sha256": "c",
                "result_sha256": sha256_text("a,b\n"),
            },
        },
    )
    assert ReadDedupIndex.from_projection([node]).lookup("k", "c") is not None
    pruned = ReadDedupIndex.from_projection([node], pruned_call_ids={"r1"})
    assert pruned.lookup("k", "c") is None and len(pruned) == 0
    # unrelated pruned ids do not affect visible reads
    assert ReadDedupIndex.from_projection([node], {"other"}).lookup("k", "c") is not None


async def test_bug3_reread_after_pre_llm_pruning_is_not_dedup_blocked() -> None:
    w = make_world(
        [
            calls(("r1", "read_file", {"path": "/uploads/data.csv"})),
            say("first answer"),
            calls(("r2", "read_file", {"path": "/uploads/data.csv"})),
            say("second answer"),
        ]
    )
    s = await w.store.create_session(ALICE)
    root = await w.store.append_node(
        ALICE, SessionNode(session_id=s.id, node_type=NodeType.USER, payload={"text": "seed"})
    )
    w.arts.add(ALICE, s.id, root.branch_id, "/uploads/data.csv", DATA, "text/csv", node_id=root.id)
    await w.orch.run_turn(ALICE, s.id, "analyse")
    assert _tool_results(w)["r1"] == DATA.decode()

    # Pre-LLM pruning: a prune-only checkpoint replaces r1's output with a stub but keeps
    # every raw node in the projection.
    session = await w.store.get_session(ALICE, s.id)
    await w.store.append_node(
        ALICE,
        SessionNode(
            session_id=s.id,
            node_type=NodeType.COMPACTION,
            parent_id=session.active_leaf_id,
            first_kept_id=root.id,
            payload={"summary": "", PRUNED_KEY: {"r1": "[old read_file output pruned]"}},
        ),
    )
    r = await w.orch.run_turn(ALICE, s.id, "look again")
    assert r.outcome is TurnOutcome.COMPLETED
    seen = [m.content for m in w.llm.requests[2].messages if m.tool_call_id == "r1"]
    assert seen == ["[old read_file output pruned]"]  # the LLM only ever saw the stub
    assert _tool_results(w)["r2"] == DATA.decode()  # so the file is really re-read


# =============================================================================== #4 apply_patch


async def test_bug4_fuzzy_patch_mid_line_keeps_following_space() -> None:
    w = fs_world()
    w.put("/a.txt", "say “hello” world\n".encode())
    res = await w.call(
        "apply_patch",
        {"path": "/a.txt", "edits": [{"old_text": 'say "hello"', "new_text": 'say "hi"'}]},
    )
    assert not res.record.is_error, res.record.content
    assert res.metadata["fuzzy_edits"] == [1]
    assert w.arts.latest("/a.txt") == b'say "hi" world\n'


async def test_bug4_fuzzy_patch_mid_line_keeps_tabs_and_multiple_spaces() -> None:
    w = fs_world()
    w.put("/b.txt", "x = “1” \t  # keep\n".encode())
    res = await w.call(
        "apply_patch",
        {"path": "/b.txt", "edits": [{"old_text": 'x = "1"', "new_text": 'x = "2"'}]},
    )
    assert not res.record.is_error, res.record.content
    assert w.arts.latest("/b.txt") == b'x = "2" \t  # keep\n'


@pytest.mark.parametrize(
    ("original", "expected"),
    [
        ("say “hello”   \nnext\n", b'say "hi"\nnext\n'),  # end of line (LF)
        ("say “hello” \t\r\nnext\r\n", b'say "hi"\r\nnext\r\n'),  # end of line (CRLF)
        ("say “hello”  ", b'say "hi"'),  # end of file
    ],
)
async def test_bug4_fuzzy_patch_still_eats_trailing_whitespace_at_eol(original, expected) -> None:
    w = fs_world()
    w.put("/c.txt", original.encode())
    res = await w.call(
        "apply_patch",
        {"path": "/c.txt", "edits": [{"old_text": 'say "hello"', "new_text": 'say "hi"'}]},
    )
    assert not res.record.is_error, res.record.content
    assert w.arts.latest("/c.txt") == expected


# =============================================================================== #5 tool_choice


async def test_bug5_adapter_drops_required_tool_choice_without_tools() -> None:
    from pydantic_ai.messages import ModelResponse, TextPart

    seen: dict[str, Any] = {}

    def fn(messages: list[Any], info: Any) -> ModelResponse:
        seen["settings"] = dict(info.model_settings or {})
        seen["tools"] = [t.name for t in info.function_tools]
        return ModelResponse(parts=[TextPart("ok")])

    adapter = PydanticAIModelAdapter(_model(function=fn))
    _, _, settings, _ = adapter._prepare(_req(tool_choice="required"))
    assert "tool_choice" not in settings
    response = await adapter.complete(ALICE, _req(tool_choice="required"))  # no UserError
    assert response.content == "ok" and "tool_choice" not in seen["settings"]
    # tools hidden by allow_tool_calls=False count as "no tools" too
    _, _, hidden, _ = adapter._prepare(
        _req(tools=("grep",), tool_choice="required", allow_tool_calls=False)
    )
    assert "tool_choice" not in hidden
    # with tools the knob is forwarded unchanged; "none" is always safe
    await adapter.complete(ALICE, _req(tools=("grep",), tool_choice="required"))
    assert seen["settings"]["tool_choice"] == "required" and seen["tools"] == ["grep"]
    _, _, none_settings, _ = adapter._prepare(_req(tool_choice="none"))
    assert none_settings["tool_choice"] == "none"


async def test_bug5_orchestrator_skips_required_when_every_tool_is_hidden() -> None:
    w = plan_world([say("plain answer")])
    every_tool = sorted(w.registry.names())
    _, r = await run(w, plan={"first_iter_tool_choice": "required", "disabled_tools": every_tool})
    assert r.outcome is TurnOutcome.COMPLETED and r.final_text == "plain answer"
    assert w.llm.requests[0].tools == ()
    assert w.llm.requests[0].tool_choice is None


async def test_bug5_orchestrator_still_forces_required_when_tools_exist() -> None:
    w = plan_world([calls(("c1", "mcp_lookup", {})), say("x")])
    await run(w, plan={"first_iter_tool_choice": "required"})
    assert w.llm.requests[0].tool_choice == "required"


# =============================================================================== #6 HITL decision


@pytest.mark.parametrize("decision", ["approve", "reject", "cancel"])
def test_bug6_hitl_answer_request_accepts_explicit_decision(decision) -> None:
    body = HitlAnswerRequest(session_id="s", turn_id="t", answer="anything", decision=decision)
    assert body.decision == decision
    bare = HitlAnswerRequest(session_id="s", turn_id="t", decision=decision)
    assert bare.answer == "" and bare.decision == decision  # a button needs no text


def test_bug6_hitl_answer_request_is_backward_compatible() -> None:
    body = HitlAnswerRequest(session_id="s", turn_id="t", answer="approve")
    assert body.decision is None
    with pytest.raises(pydantic.ValidationError):
        HitlAnswerRequest(session_id="s", turn_id="t")  # neither answer nor decision
    with pytest.raises(pydantic.ValidationError):
        HitlAnswerRequest(session_id="s", turn_id="t", answer="x", decision="maybe")
    with pytest.raises(pydantic.ValidationError):  # still extra="forbid"
        HitlAnswerRequest(session_id="s", turn_id="t", answer="x", user_id="mallory")


async def test_bug6_explicit_cancel_beats_long_answer_text() -> None:
    w, sid, r = await _gated_world(say("never reached"))
    answer = "Sure, I think you should go ahead and run that code for me right now."
    done = await w.orch.submit_hitl_response(PLAN_ALICE, sid, r.turn_id, answer, decision="cancel")
    assert done.outcome is TurnOutcome.CANCELLED
    assert w.sandbox.requests == [] and w.kb.ctxs == []
    assert (await w.store.get_session(PLAN_ALICE, sid)).status is TurnStatus.IDLE


async def test_bug6_explicit_approve_runs_tool_despite_free_text() -> None:
    w, sid, r = await _gated_world(say("all done"))
    answer = "Looks fine to me, but please double-check the output afterwards."
    done = await w.orch.submit_hitl_response(PLAN_ALICE, sid, r.turn_id, answer, decision="approve")
    assert done.outcome is TurnOutcome.COMPLETED
    assert len(w.sandbox.requests) == 1  # heuristic would have rejected this text


async def test_bug6_explicit_reject_beats_approve_word() -> None:
    w, sid, r = await _gated_world(say("ok, not running it"))
    done = await w.orch.submit_hitl_response(PLAN_ALICE, sid, r.turn_id, "yes", decision="reject")
    assert done.outcome is TurnOutcome.COMPLETED and w.sandbox.requests == []
    assert "REJECTED" in _tool_results(w)["c2"]


async def test_bug6_heuristic_still_applies_without_decision() -> None:
    w, sid, r = await _gated_world()
    done = await w.orch.submit_hitl_response(PLAN_ALICE, sid, r.turn_id, "cancel")
    assert done.outcome is TurnOutcome.CANCELLED and w.sandbox.requests == []


async def test_bug6_turn_service_forwards_decision() -> None:
    w, sid, r = await _gated_world(say("never reached"))
    svc = TurnService(w.orch, w.store, w.queue, w.bus)
    await svc.submit_hitl_response(PLAN_ALICE, sid, r.turn_id, "go ahead!", decision="cancel")
    done = await svc.wait(PLAN_ALICE, r.turn_id, timeout_seconds=5)
    assert done.outcome is TurnOutcome.CANCELLED and w.sandbox.requests == []


async def test_bug6_turn_service_cancel_unblocks_waiting_hitl() -> None:
    w, sid, r = await _gated_world(say("never reached"))
    assert (await w.store.get_session(PLAN_ALICE, sid)).status is TurnStatus.WAITING_HITL
    svc = TurnService(w.orch, w.store, w.queue, w.bus)
    await svc.cancel_turn(PLAN_ALICE, sid)
    done = await svc.wait(PLAN_ALICE, r.turn_id, timeout_seconds=5)
    assert done.outcome is TurnOutcome.CANCELLED
    assert w.sandbox.requests == [] and w.kb.ctxs == []
    session = await w.store.get_session(PLAN_ALICE, sid)
    assert session.status is TurnStatus.IDLE and session.active_turn_id is None
    assert any(s.signal_type is ControlSignalType.CANCEL for s in w.bus.published)
    assert w.bus.of(StreamEventType.DONE)[-1].payload["outcome"] == "cancelled"


async def test_bug6_turn_service_cancel_of_idle_session_only_signals() -> None:
    w = make_world()
    s = await w.store.create_session(ALICE)
    svc = TurnService(w.orch, w.store, w.queue, w.bus)
    await svc.cancel_turn(ALICE, s.id)
    assert (await w.store.get_session(ALICE, s.id)).status is TurnStatus.IDLE
    assert len(w.bus.published) == 1


# =============================================================================== #11 usage anchor


def _usage(prompt: int, completion: int) -> LLMStreamDelta:
    return LLMStreamDelta(usage=LLMUsage(prompt, completion, 0))


async def test_bug11_length_continuation_persists_last_prompt_tokens() -> None:
    w = make_world(
        [
            [LLMStreamDelta(text="part one "), _usage(1000, 50),
             LLMStreamDelta(finish_reason=FinishReason.LENGTH)],
            [LLMStreamDelta(text="part two"), _usage(1200, 30),
             LLMStreamDelta(finish_reason=FinishReason.STOP)],
        ]
    )  # fmt: skip
    s = await w.store.create_session(ALICE)
    r = await w.orch.run_turn(ALICE, s.id, "write a long answer")
    assert r.outcome is TurnOutcome.COMPLETED and r.final_text == "part one part two"
    final = next(
        n
        for n in w.store.nodes.values()
        if n.node_type is NodeType.ASSISTANT and n.payload.get("final")
    )
    assert final.payload["usage"]["prompt_tokens"] == 1200  # context size, not 2200
    assert final.payload["usage"]["completion_tokens"] == 80
    assert reported_usage(final) == (1200, 80)  # what anchored_estimate reads
    totals = w.bus.of(StreamEventType.DONE)[-1].payload["usage"]
    assert totals["prompt_tokens"] == 2200 and totals["completion_tokens"] == 80  # billing


# =============================================================================== #12 resume


async def test_bug12_resume_from_turn_started_runs_iteration_zero() -> None:
    w = make_world([say("recovered answer")])
    s = await w.store.create_session(ALICE)
    turn = "turn-crashed-before-first-llm-call"
    await w.store.append_node(
        ALICE,
        SessionNode(
            session_id=s.id, node_type=NodeType.USER, payload={"text": "hi", "turn_id": turn}
        ),
    )
    plan = TurnPlan(max_iterations=1, first_iter_tool_choice="required")
    await w.store.save_checkpoint(
        ALICE,
        TurnCheckpoint(
            turn_id=turn,
            session_id=s.id,
            phase=CheckpointPhase.TURN_STARTED,
            iteration=0,
            extra={"user_query": "hi", TURN_PLAN_KEY: plan.to_dict()},
        ),
    )
    r = await w.orch.resume_turn(ALICE, s.id)
    assert r is not None and r.turn_id == turn
    assert r.outcome is TurnOutcome.COMPLETED and r.final_text == "recovered answer"
    assert len(w.llm.requests) == 1
    assert w.llm.requests[0].tool_choice == "required"  # iteration 0 knob applied


# =============================================================================== #13 breaker


class _Clock:
    def __init__(self) -> None:
        self.now = 1_000.0

    def __call__(self) -> float:
        return self.now


async def test_bug13_half_open_circuit_admits_a_single_probe() -> None:
    clock = _Clock()
    bus = HookBus(clock=clock, breaker_threshold=1, breaker_cooldown_seconds=60)
    entered = {"n": 0}
    behaviour = {"hang": True}

    class Slow(PreToolHook):
        name = "slow"
        timeout_seconds = 0.05

        async def handle(self, ctx: HookContext) -> None:
            entered["n"] += 1
            if behaviour["hang"]:
                await asyncio.sleep(5)

    bus.register(Slow())

    async def fire():
        return await bus.dispatch(HookPoint.PRE_TOOL, ALICE, payload={})

    await fire()  # one timeout trips the breaker (threshold=1)
    assert bus.is_suppressed("slow") and entered["n"] == 1
    clock.now += 61  # cooldown expired: half-open

    outs = await asyncio.gather(*(fire() for _ in range(5)))
    assert entered["n"] == 2  # exactly ONE probe entered the hanging hook
    kinds = sorted(o.failures[0].error_type for o in outs)
    assert kinds == [CIRCUIT_OPEN_ERROR] * 4 + ["TimeoutError"]
    assert bus.is_suppressed("slow")  # the failed probe re-opened the circuit

    clock.now += 61
    behaviour["hang"] = False
    outs = await asyncio.gather(*(fire() for _ in range(5)))
    # the successful probe closes the breaker; nobody is left stuck behind a stale flag
    assert any(o.executed == ("slow",) for o in outs)
    assert not bus.is_suppressed("slow")
    before = entered["n"]
    outs = await asyncio.gather(*(fire() for _ in range(3)))
    assert entered["n"] == before + 3 and all(o.executed == ("slow",) for o in outs)


async def test_bug13_probe_flag_cleared_when_probe_raises() -> None:
    clock = _Clock()
    bus = HookBus(clock=clock, breaker_threshold=1, breaker_cooldown_seconds=10)
    mode = {"v": "hang"}

    class Flaky(PreToolHook):
        name = "flaky"
        timeout_seconds = 0.02

        async def handle(self, ctx: HookContext) -> None:
            if mode["v"] == "hang":
                await asyncio.sleep(5)
            if mode["v"] == "boom":
                raise RuntimeError("boom")

    bus.register(Flaky())
    await bus.dispatch(HookPoint.PRE_TOOL, ALICE, payload={})
    clock.now += 11
    mode["v"] = "boom"
    out = await bus.dispatch(HookPoint.PRE_TOOL, ALICE, payload={})
    assert out.failures[0].error_type == "RuntimeError"
    mode["v"] = "ok"
    out = await bus.dispatch(HookPoint.PRE_TOOL, ALICE, payload={})  # not wedged half-open
    assert out.executed == ("flaky",) and not bus.is_suppressed("flaky")


# =============================================================================== #17 redis pubsub


class _BrokenPubSub(FakePubSub):
    async def unsubscribe(self, channel: str) -> None:
        raise ConnectionError("broken pipe")


async def test_bug17_pubsub_closed_even_when_unsubscribe_raises() -> None:
    redis = FakeRedis()
    broken: list[_BrokenPubSub] = []

    def pubsub() -> _BrokenPubSub:
        ps = _BrokenPubSub(redis)
        broken.append(ps)
        return ps

    redis.pubsub = pubsub  # type: ignore[method-assign]
    bus = RedisBusAdapter(redis, pubsub_poll_seconds=0.01)
    sid = "6f1c2a8e-1d7b-4b3e-9a51-0c4f5e6d7a8b"
    agen = bus.subscribe_control(ALICE, sid)
    task = asyncio.create_task(agen.__anext__())
    await asyncio.sleep(0.03)
    assert broken and not broken[0].closed
    task.cancel()  # the SSE client disconnected
    with pytest.raises(ConnectionError):  # the unsubscribe error still surfaces …
        await task
    assert broken[0].closed  # … but the connection was released
