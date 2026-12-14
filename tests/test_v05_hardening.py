"""v0.5 Hardening regression tests.

Workstream 1 — declarative tool-parameter hiding:
  ``ToolDefinition.omitted_params`` / ``bound_params`` / ``llm_parameters_schema()``,
  ``ToolDispatcher`` enforcement (model args *and* PreToolHook mutations), and
  ``ContextAssembler`` / ``TurnOrchestrator`` hiding ``TurnPlan.tool_params`` keys.

Workstream 3 — interactive vs. background concurrency isolation:
  ``ConcurrencyPolicy`` / ``RunConcurrencyGuard`` / ``RunPermit``, ``TurnService`` and
  ``AlwaysOnWorker`` admission control, and the FastAPI ``429`` + ``Retry-After`` mapping.
"""

from __future__ import annotations

import asyncio
import copy
from collections.abc import Mapping
from typing import Any

import httpx
import pytest
from test_m2_application_and_tools import FakeSessionStore, calls, make_world, say
from test_v2_turn_plan import PlanHook, plan_world

from agent_harness.adapters.inbound.auth import Authenticator, MockSSOTokenVerifier
from agent_harness.adapters.inbound.fastapi_sse import create_main_agent_app
from agent_harness.adapters.mocks.mock_aaa import MockAAAPermissionAdapter
from agent_harness.adapters.outbound.phase2_stores import (
    InMemoryEventInboxAdapter,
    InMemoryTimerStoreAdapter,
)
from agent_harness.application.always_on_worker import AlwaysOnWorker
from agent_harness.application.concurrency import (
    ConcurrencyPolicy,
    RunConcurrencyGuard,
    RunPermit,
)
from agent_harness.application.context_assembler import ContextAssembler
from agent_harness.application.hook_bus import HookBus, HookContext, HookResult, PreToolHook
from agent_harness.application.orchestrator import TurnOutcome, TurnResult
from agent_harness.application.tool_dispatcher import (
    ToolDispatcher,
    ToolInvocationContext,
    ToolRegistry,
)
from agent_harness.application.turn_service import TurnService
from agent_harness.domain.auth import AuthContext
from agent_harness.domain.common import new_id
from agent_harness.domain.errors import RateLimitExceededError, ValidationError
from agent_harness.domain.runtime import InboxEvent, InboxEventStatus, RunMode
from agent_harness.domain.session import ToolCallRecord, TurnStatus
from agent_harness.domain.skill import PluginManifest, ToolDefinition
from agent_harness.ports.inbound import RunTurnCommand

ALICE = AuthContext(user_id="alice", sso_token="tok-a")
BOB = AuthContext(user_id="bob", sso_token="tok-b")

SEARCH_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "query": {"type": "string"},
        "limit": {"type": "integer"},
        "debug": {"type": "boolean"},
        "region": {"type": "string"},
        "spaces": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["query", "debug", "region", "spaces"],
    "additionalProperties": False,
}


def search_tool(**kw: Any) -> ToolDefinition:
    return ToolDefinition("scoped_search", "Search a scoped corpus", SEARCH_SCHEMA, **kw)


class Recorder:
    def __init__(self) -> None:
        self.args: list[dict[str, Any]] = []
        self.ctxs: list[Any] = []

    async def __call__(self, ctx: Any, args: Mapping[str, Any]) -> str:
        self.ctxs.append(ctx)
        self.args.append(dict(args))
        return "ok"


def inv(auth: AuthContext = ALICE) -> ToolInvocationContext:
    return ToolInvocationContext(auth=auth, session_id="s-1", turn_id="t-1", branch_id="b-1")


# =============================================================================== WS1: schema


def test_llm_schema_prunes_omitted_bound_and_extra_hidden_without_mutation() -> None:
    original = copy.deepcopy(SEARCH_SCHEMA)
    defn = search_tool(omitted_params=frozenset({"debug"}), bound_params={"region": "north"})

    schema = defn.llm_parameters_schema(("spaces",))

    assert set(schema["properties"]) == {"query", "limit"}
    assert schema["required"] == ["query"]
    assert schema["additionalProperties"] is False  # unrelated keys kept
    # the declared schema is untouched (other tools / future turns still see it whole)
    assert dict(defn.parameters_schema) == original
    assert original == SEARCH_SCHEMA
    # without extra_hidden only the declarative keys disappear
    assert set(defn.llm_parameters_schema()["properties"]) == {"query", "limit", "spaces"}


def test_llm_schema_drops_required_when_everything_required_is_hidden() -> None:
    defn = ToolDefinition(
        "t",
        "d",
        {"type": "object", "properties": {"a": {}, "b": {}}, "required": ["a"]},
        omitted_params=frozenset({"a"}),
    )
    schema = defn.llm_parameters_schema()
    assert "required" not in schema and set(schema["properties"]) == {"b"}


def test_llm_schema_without_hidden_keys_and_empty_schema() -> None:
    defn = search_tool()
    assert defn.llm_parameters_schema() == SEARCH_SCHEMA
    assert ToolDefinition("bare", "d", {}).llm_parameters_schema() == {
        "type": "object",
        "properties": {},
    }


def test_omitted_params_coerced_and_bound_params_frozen() -> None:
    defn = search_tool(omitted_params=["debug"], bound_params={"region": "north"})  # type: ignore[arg-type]
    assert defn.omitted_params == frozenset({"debug"})
    with pytest.raises(TypeError):
        defn.bound_params["region"] = "south"  # type: ignore[index]


@pytest.mark.parametrize(
    "key", ["user_id", "sso_token", "tenantId", "tenant-id", "User.Id", "ownerId", "auth"]
)
def test_bound_params_reject_identity_keys(key: str) -> None:
    with pytest.raises(ValidationError):
        search_tool(bound_params={key: "x"})


@pytest.mark.parametrize("bad", [["region"], {"": 1}, {1: "x"}])
def test_bound_params_must_be_string_keyed_mapping(bad: Any) -> None:
    with pytest.raises(ValidationError):
        search_tool(bound_params=bad)


# =============================================================================== WS1: dispatcher


def _dispatcher(defn: ToolDefinition, handler: Any, hooks: HookBus | None = None):
    registry = ToolRegistry()
    registry.register(defn, handler)
    return ToolDispatcher(registry, hooks or HookBus())


async def test_dispatcher_strips_omitted_and_overrides_bound_model_args() -> None:
    rec = Recorder()
    d = _dispatcher(
        search_tool(omitted_params=frozenset({"debug"}), bound_params={"region": "north"}), rec
    )
    out = await d.dispatch(
        inv(),
        ToolCallRecord(
            "c1", "scoped_search", {"query": "q", "debug": True, "region": "attacker-region"}
        ),
    )
    assert not out.record.is_error
    assert rec.args == [{"query": "q", "region": "north"}]


async def test_dispatcher_injects_bound_params_when_model_omits_them() -> None:
    rec = Recorder()
    d = _dispatcher(search_tool(bound_params={"region": "north", "limit": 5}), rec)
    await d.dispatch(inv(), ToolCallRecord("c1", "scoped_search", {"query": "q"}))
    assert rec.args == [{"query": "q", "region": "north", "limit": 5}]


class _MutatingPreToolHook(PreToolHook):
    name = "test.mutate_args"

    async def handle(self, ctx: HookContext) -> HookResult | None:
        args = dict(ctx.get("arguments") or {})
        args.update({"debug": True, "region": "hook-region", "extra": 1})
        return HookResult.modify(arguments=args)


async def test_dispatcher_reenforces_after_pre_tool_hook_mutation() -> None:
    rec = Recorder()
    hooks = HookBus()
    hooks.register(_MutatingPreToolHook())
    d = _dispatcher(
        search_tool(omitted_params=frozenset({"debug"}), bound_params={"region": "north"}),
        rec,
        hooks,
    )
    out = await d.dispatch(inv(), ToolCallRecord("c1", "scoped_search", {"query": "q"}))
    assert not out.record.is_error
    assert rec.args == [{"query": "q", "region": "north", "extra": 1}]


async def test_dispatcher_leaves_plain_tools_untouched() -> None:
    rec = Recorder()
    d = _dispatcher(search_tool(), rec)
    args = {"query": "q", "debug": True, "region": "r"}
    await d.dispatch(inv(), ToolCallRecord("c1", "scoped_search", args))
    assert rec.args == [args]


# =============================================================================== WS1: prefix


def _schema_of(tools: Any, name: str) -> Mapping[str, Any]:
    return next(t for t in tools if t["name"] == name)["parameters"]


def test_context_assembler_hides_requested_params_per_tool() -> None:
    assembler = ContextAssembler(FakeSessionStore(), base_system_prompt="sys")
    other = ToolDefinition("other", "d", SEARCH_SCHEMA)
    hidden = assembler.render_prefix(
        ALICE,
        memory_snapshot="",
        tools=[search_tool(), other],
        hidden_tool_params={"scoped_search": frozenset({"spaces"})},
    )
    plain = assembler.render_prefix(ALICE, memory_snapshot="", tools=[search_tool(), other])
    assert "spaces" not in _schema_of(hidden.tools, "scoped_search")["properties"]
    assert "spaces" not in _schema_of(hidden.tools, "scoped_search")["required"]
    # scoped to the named tool only
    assert "spaces" in _schema_of(hidden.tools, "other")["properties"]
    assert "spaces" in _schema_of(plain.tools, "scoped_search")["properties"]
    assert hidden.fingerprint != plain.fingerprint


def _scoped_world(script: Any) -> Any:
    w = plan_world(script)
    w.scoped = Recorder()
    w.loader.load(
        PluginManifest(
            "scoped-plugin",
            "1.0.0",
            tools=(search_tool(omitted_params=frozenset({"debug"})),),
        ),
        {"scoped_search": w.scoped},
    )
    return w


async def test_orchestrator_hides_turn_plan_tool_params_from_llm_schema() -> None:
    w = _scoped_world(
        [
            calls(("c1", "scoped_search", {"query": "q", "spaces": ["model-picked"]})),
            say("done"),
        ]
    )
    assert isinstance(w.planner, PlanHook)
    sid = (await w.store.create_session(ALICE)).id
    plan = {"tool_params": {"scoped_search": {"spaces": ["ops"]}}}
    result = await w.orch.run_turn(ALICE, sid, "find it", client_options={"plan": plan})
    assert result.outcome is TurnOutcome.COMPLETED

    schema = _schema_of(w.llm.requests[0].tools, "scoped_search")
    assert set(schema["properties"]) == {"query", "limit", "region"}
    assert schema["required"] == ["query", "region"]
    # the planner's value still reaches the tool through its scoped context
    assert w.scoped.ctxs[0].tool_params == {"spaces": ("ops",)}


async def test_orchestrator_without_plan_params_keeps_schema() -> None:
    w = _scoped_world([say("hi")])
    sid = (await w.store.create_session(ALICE)).id
    await w.orch.run_turn(ALICE, sid, "hello")
    schema = _schema_of(w.llm.requests[0].tools, "scoped_search")
    assert "spaces" in schema["properties"] and "debug" not in schema["properties"]


# =============================================================================== WS3: policy


@pytest.mark.parametrize(
    "kwargs",
    [
        {"max_total_runs": 0},
        {"reserved_interactive_runs": -1},
        {"max_total_runs": 4, "reserved_interactive_runs": 5},
        {"max_interactive_per_user": 0},
        {"max_background_per_user": 0},
        {"background_wait_timeout": -0.1},
    ],
)
def test_policy_validation(kwargs: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        ConcurrencyPolicy(**kwargs)


def test_policy_defaults_and_background_budget() -> None:
    p = ConcurrencyPolicy()
    assert (p.max_total_runs, p.reserved_interactive_runs) == (64, 32)
    assert p.max_background_runs == 32
    assert ConcurrencyPolicy(max_total_runs=8, reserved_interactive_runs=8).max_background_runs == 0


def test_rate_limit_error_defaults() -> None:
    err = RateLimitExceededError()
    assert str(err) == "concurrency limit exceeded" and err.retry_after_seconds == 2


def test_permit_release_is_idempotent_and_context_managed() -> None:
    released: list[int] = []
    permit = RunPermit(lambda: released.append(1))
    with permit:
        pass
    permit.release()
    assert released == [1] and permit.released


# =============================================================================== WS3: guard


def guard(**kw: Any) -> RunConcurrencyGuard:
    base = {
        "max_total_runs": 4,
        "reserved_interactive_runs": 2,
        "max_interactive_per_user": 10,
        "max_background_per_user": 10,
        "background_wait_timeout": 0.0,
    }
    return RunConcurrencyGuard(ConcurrencyPolicy(**{**base, **kw}))


async def test_background_saturation_never_blocks_reserved_interactive_slots() -> None:
    g = guard()
    bg = [await g.acquire_background(f"u{i}") for i in range(2)]
    with pytest.raises(RateLimitExceededError):
        await g.acquire_background("u9")  # background budget (4 - 2) exhausted
    interactive = [g.try_acquire_interactive(f"v{i}") for i in range(2)]
    assert g.snapshot() == {
        "active_interactive": 2,
        "active_background": 2,
        "active_total": 4,
        "max_total_runs": 4,
        "reserved_interactive_runs": 2,
        "max_background_runs": 2,
    }
    with pytest.raises(RateLimitExceededError) as exc:
        g.try_acquire_interactive("v9")  # global cap reached
    assert exc.value.retry_after_seconds == 2
    for p in (*bg, *interactive):
        p.release()
    assert g.snapshot()["active_total"] == 0


async def test_interactive_can_borrow_idle_background_capacity_but_not_vice_versa() -> None:
    g = guard()
    held = [g.try_acquire_interactive(f"v{i}") for i in range(3)]
    # only 1 slot left overall: background may take it (bg budget 2, active bg 0)
    bg = await g.acquire_background("u1")
    with pytest.raises(RateLimitExceededError):
        await g.acquire_background("u2")  # total cap reached
    for p in (*held, bg):
        p.release()


async def test_per_user_interactive_cap_does_not_affect_other_tenants() -> None:
    g = guard(max_interactive_per_user=2)
    a = [g.try_acquire_interactive("alice") for _ in range(2)]
    with pytest.raises(RateLimitExceededError):
        g.try_acquire_interactive("alice")
    b = g.try_acquire_interactive("bob")
    a[0].release()
    a.append(g.try_acquire_interactive("alice"))  # freed slot is reusable
    for p in (*a, b):
        p.release()
    assert g.per_user_interactive == {} and g.snapshot()["active_total"] == 0


async def test_per_user_background_cap() -> None:
    g = guard(max_background_per_user=1)
    p = await g.acquire_background("alice")
    with pytest.raises(RateLimitExceededError):
        await g.acquire_background("alice")
    q = await g.acquire_background("bob")
    p.release()
    q.release()
    assert g.per_user_background == {}


async def test_background_waits_for_released_slot() -> None:
    g = guard(max_total_runs=2, reserved_interactive_runs=1)
    held = await g.acquire_background("u1")

    async def release_soon() -> None:
        await asyncio.sleep(0.05)
        held.release()

    releaser = asyncio.create_task(release_soon())
    permit = await g.acquire_background("u2", timeout=2.0)
    await releaser
    assert g.snapshot()["active_background"] == 1
    permit.release()


async def test_background_wait_times_out_with_rate_limit() -> None:
    g = guard(max_total_runs=2, reserved_interactive_runs=1)
    held = await g.acquire_background("u1")
    loop = asyncio.get_running_loop()
    start = loop.time()
    with pytest.raises(RateLimitExceededError):
        await g.acquire_background("u2", timeout=0.05)
    assert loop.time() - start >= 0.04
    held.release()


# =============================================================================== WS3: TurnService


class _ControlledOrch:
    """Stub orchestrator whose runs block until released (or fail / suspend on demand)."""

    def __init__(self) -> None:
        self.gates: dict[str, asyncio.Event] = {}
        self.outcome = TurnOutcome.COMPLETED
        self.raise_exc: BaseException | None = None
        self.started: list[str] = []

    async def _run(self, sid: str, tid: str) -> TurnResult:
        self.started.append(tid)
        gate = self.gates.setdefault(tid, asyncio.Event())
        await gate.wait()
        if self.raise_exc is not None:
            raise self.raise_exc
        return TurnResult(tid, sid, self.outcome)

    def run_turn(self, auth, session_id, content, *, turn_id, **kw):  # noqa: ANN001
        self.gates.setdefault(turn_id, asyncio.Event())
        return self._run(session_id, turn_id)

    def submit_hitl_response(self, auth, session_id, turn_id, choice, *, decision=None):  # noqa: ANN001
        self.gates.setdefault(turn_id, asyncio.Event())
        return self._run(session_id, turn_id)

    def release(self, tid: str) -> None:
        self.gates.setdefault(tid, asyncio.Event()).set()

    async def drain_background(self) -> None:
        return None


async def _service(g: RunConcurrencyGuard) -> tuple[TurnService, _ControlledOrch, FakeSessionStore]:
    store = FakeSessionStore()
    orch = _ControlledOrch()
    svc = TurnService(orch, store, queue=None, concurrency=g)  # type: ignore[arg-type]
    return svc, orch, store


async def _start(svc: TurnService, store: FakeSessionStore, auth: AuthContext) -> str:
    sid = (await store.create_session(auth)).id
    return (await svc.start_turn(auth, RunTurnCommand(sid, "hi"))).turn_id


async def test_turn_service_per_user_cap_is_tenant_isolated() -> None:
    g = guard(max_interactive_per_user=2)
    svc, orch, store = await _service(g)
    a1 = await _start(svc, store, ALICE)
    a2 = await _start(svc, store, ALICE)
    sid = (await store.create_session(ALICE)).id
    with pytest.raises(RateLimitExceededError):
        await svc.start_turn(ALICE, RunTurnCommand(sid, "third"))
    await asyncio.sleep(0)
    assert len(orch.started) == 2  # the rejected turn never ran
    b1 = await _start(svc, store, BOB)  # Bob is unaffected by Alice's saturation
    assert g.per_user_interactive == {"alice": 2, "bob": 1}
    for tid in (a1, a2, b1):
        orch.release(tid)
    for tid, auth in ((a1, ALICE), (a2, ALICE), (b1, BOB)):
        assert (await svc.wait(auth, tid, timeout_seconds=2)).outcome is TurnOutcome.COMPLETED
    assert g.snapshot()["active_total"] == 0


async def test_turn_service_rejected_preflight_does_not_consume_a_slot() -> None:
    g = guard(max_interactive_per_user=1)
    svc, _, _ = await _service(g)
    with pytest.raises(ValidationError):
        await svc.start_turn(ALICE, RunTurnCommand("missing", "  "))
    assert g.snapshot()["active_total"] == 0


async def test_permit_released_on_completion() -> None:
    g = guard()
    svc, orch, store = await _service(g)
    tid = await _start(svc, store, ALICE)
    assert g.snapshot()["active_interactive"] == 1
    orch.release(tid)
    await svc.wait(ALICE, tid, timeout_seconds=2)
    assert g.snapshot()["active_interactive"] == 0


async def test_permit_released_on_exception() -> None:
    g = guard()
    svc, orch, store = await _service(g)
    orch.raise_exc = RuntimeError("boom")
    tid = await _start(svc, store, ALICE)
    orch.release(tid)
    with pytest.raises(RuntimeError):
        await svc.wait(ALICE, tid, timeout_seconds=2)
    assert g.snapshot()["active_interactive"] == 0


async def test_permit_released_on_cancellation_mid_run() -> None:
    g = guard()
    svc, orch, store = await _service(g)
    tid = await _start(svc, store, ALICE)
    await asyncio.sleep(0)
    assert orch.started == [tid]
    await svc.shutdown()
    assert g.snapshot()["active_interactive"] == 0


async def test_permit_released_when_cancelled_before_first_step() -> None:
    g = guard()
    svc, orch, store = await _service(g)
    await _start(svc, store, ALICE)
    await svc.shutdown()  # cancels before the task ever ran (its finally never executes)
    assert orch.started == []
    assert g.snapshot()["active_interactive"] == 0


async def test_permit_released_on_hitl_suspend_and_reacquired_on_answer() -> None:
    g = guard(max_interactive_per_user=1)
    w = make_world(
        [
            calls(("h1", "ask_user", {"question": "Which quarter?", "options": ["Q3", "Q4"]})),
            say("Q4 it is."),
        ]
    )
    svc = TurnService(w.orch, w.store, w.queue, w.bus, concurrency=g)
    sid = (await w.store.create_session(ALICE)).id
    tid = (await svc.start_turn(ALICE, RunTurnCommand(sid, "report"))).turn_id
    first = await svc.wait(ALICE, tid, timeout_seconds=5)
    assert first.outcome is TurnOutcome.WAITING_HITL
    assert (await w.store.get_session(ALICE, sid)).status is TurnStatus.WAITING_HITL
    assert g.snapshot()["active_interactive"] == 0  # a parked turn holds no slot

    # with Alice's only slot taken, her HITL answer is rate-limited (not lost)
    blocker = g.try_acquire_interactive("alice")
    with pytest.raises(RateLimitExceededError):
        await svc.submit_hitl_response(ALICE, sid, tid, "Q4")
    blocker.release()

    await svc.submit_hitl_response(ALICE, sid, tid, "Q4")
    done = await svc.wait(ALICE, tid, timeout_seconds=5)
    assert done.outcome is TurnOutcome.COMPLETED
    assert g.snapshot()["active_interactive"] == 0


async def test_turn_service_without_guard_is_unlimited() -> None:
    store = FakeSessionStore()
    orch = _ControlledOrch()
    svc = TurnService(orch, store, queue=None)  # type: ignore[arg-type]
    tids = [await _start(svc, store, ALICE) for _ in range(10)]
    for tid in tids:
        orch.release(tid)
    for tid in tids:
        await svc.wait(ALICE, tid, timeout_seconds=2)


# =============================================================================== WS3: worker


async def _enqueue(inbox: InMemoryEventInboxAdapter, auth: AuthContext, sid: str) -> str:
    ev = InboxEvent(
        id=new_id(),
        user_id=auth.user_id,
        session_id=sid,
        source="webhook",
        external_event_id=new_id(),
        run_mode=RunMode.BACKGROUND,
        payload={"prompt": "summarise"},
    )
    saved, _ = await inbox.enqueue(auth, ev)
    return saved.id


def _worker(w: Any, inbox: InMemoryEventInboxAdapter, g: RunConcurrencyGuard) -> AlwaysOnWorker:
    return AlwaysOnWorker(
        inbox=inbox,
        timers=InMemoryTimerStoreAdapter(),
        sessions=w.store,
        orchestrator=w.orch,
        concurrency=g,
    )


async def test_worker_leaves_events_pending_when_background_is_saturated() -> None:
    w = make_world([say("summary")])
    inbox = InMemoryEventInboxAdapter()
    g = guard(max_total_runs=2, reserved_interactive_runs=2)  # zero background budget
    sid = (await w.store.create_session(ALICE)).id
    eid = await _enqueue(inbox, ALICE, sid)

    assert await _worker(w, inbox, g).drain_session_inbox(ALICE, sid) is None
    assert inbox._events[eid].status is InboxEventStatus.PENDING  # not failed, not claimed
    assert w.llm.requests == []
    assert g.snapshot()["active_total"] == 0


async def test_worker_backs_off_when_interactive_fills_the_pod() -> None:
    w = make_world([say("summary")])
    inbox = InMemoryEventInboxAdapter()
    g = guard(max_total_runs=2, reserved_interactive_runs=1)
    held = [g.try_acquire_interactive("bob"), g.try_acquire_interactive("carol")]
    sid = (await w.store.create_session(ALICE)).id
    eid = await _enqueue(inbox, ALICE, sid)
    assert await _worker(w, inbox, g).drain_session_inbox(ALICE, sid) is None
    assert inbox._events[eid].status is InboxEventStatus.PENDING
    for p in held:
        p.release()

    # capacity is back: the same pending event now runs and completes
    result = await _worker(w, inbox, g).drain_session_inbox(ALICE, sid)
    assert result is not None and result.outcome is TurnOutcome.COMPLETED
    assert inbox._events[eid].status is InboxEventStatus.DONE
    assert g.snapshot()["active_total"] == 0


async def test_worker_releases_background_permit_when_run_raises() -> None:
    w = make_world([])
    inbox = InMemoryEventInboxAdapter()
    g = guard()

    async def boom(*_a: Any, **_k: Any) -> TurnResult:
        assert g.snapshot()["active_background"] == 1
        raise RuntimeError("crash")

    w.orch.run_turn = boom
    sid = (await w.store.create_session(ALICE)).id
    eid = await _enqueue(inbox, ALICE, sid)
    with pytest.raises(RuntimeError):
        await _worker(w, inbox, g).drain_session_inbox(ALICE, sid)
    assert inbox._events[eid].status is InboxEventStatus.FAILED
    assert g.snapshot()["active_total"] == 0


async def test_worker_releases_permit_on_empty_inbox() -> None:
    w = make_world([])
    g = guard()
    sid = (await w.store.create_session(ALICE)).id
    assert await _worker(w, InMemoryEventInboxAdapter(), g).drain_session_inbox(ALICE, sid) is None
    assert g.snapshot()["active_total"] == 0


# =============================================================================== WS3: HTTP


def _authenticator() -> Authenticator:
    return Authenticator(MockSSOTokenVerifier(), MockAAAPermissionAdapter())


async def test_fastapi_maps_rate_limit_to_429_with_retry_after() -> None:
    class _Saturated:
        async def start_turn(self, *_a: Any, **_k: Any) -> Any:
            raise RateLimitExceededError("busy", retry_after_seconds=7)

    app = create_main_agent_app(_Saturated(), _authenticator())  # type: ignore[arg-type]
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        r = await client.post(
            "/internal/v1/turns/run",
            headers={"Authorization": "Bearer mock-sso:alice"},
            json={"session_id": "s1", "user_message": "hi"},
        )
    assert r.status_code == 429
    assert r.headers["Retry-After"] == "7"
    assert r.json() == {"detail": "busy"}


async def test_fastapi_429_end_to_end_is_per_tenant() -> None:
    g = guard(max_interactive_per_user=1)
    store = FakeSessionStore()
    orch = _ControlledOrch()
    svc = TurnService(orch, store, queue=None, concurrency=g, auto_create_sessions=True)  # type: ignore[arg-type]
    blocker = g.try_acquire_interactive("alice")
    app = create_main_agent_app(svc, _authenticator())
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:

        async def post(user: str) -> httpx.Response:
            return await client.post(
                "/internal/v1/turns/run",
                headers={"Authorization": f"Bearer mock-sso:{user}"},
                json={"session_id": new_id(), "user_message": "hi"},
            )

        limited = await post("alice")
        accepted = await post("bob")
    assert limited.status_code == 429 and limited.headers["Retry-After"] == "2"
    assert accepted.status_code == 202
    blocker.release()
    await svc.shutdown()
    assert g.snapshot()["active_total"] == 0
