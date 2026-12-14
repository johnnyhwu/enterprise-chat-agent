"""v0.2.1 (spec §18): generic ``TurnPlan`` + ``TurnPlanner`` hook + ``prompt_fragment``.

Covers: zero business vocabulary in the core, AAA-safe clamping (a plan can only narrow),
hidden tools / agents / plugins (with their prompt fragments and hooks), KV-cache prefix
stability when only ``tool_params`` change, iteration / model / reasoning / tool_choice
knobs, ``require_hitl_tools`` approval gates, namespaced ``tool_params`` / ``a2a_metadata``
isolation, ``client_options`` plumbing and cross-tenant independence.
"""

from __future__ import annotations

import ast
import asyncio
import json
import re
import sys
from collections.abc import Mapping
from pathlib import Path
from types import MappingProxyType
from typing import Any

import httpx
import pytest
from test_m2_application_and_tools import (
    FakeArtifactStore,
    FakeSessionStore,
    calls,
    make_world,
    say,
)

import agent_harness
from agent_harness.adapters.inbound.fastapi_sse import RunTurnRequest
from agent_harness.adapters.mocks.mock_domain_a2a import MockDomainA2AClientAdapter
from agent_harness.adapters.mocks.mock_mcp import MockTKMSAdapter
from agent_harness.adapters.outbound.a2a_client import GoogleA2AClientAdapter
from agent_harness.adapters.outbound.pydantic_ai_llm import MockLLMAdapter, MockTurn
from agent_harness.application.context_assembler import ContextAssembler, render_directives
from agent_harness.application.hook_bus import (
    FailurePolicy,
    HookBus,
    HookContext,
    HookPoint,
    HookResult,
    OnErrorHook,
    PostTurnHook,
    PreRunHook,
)
from agent_harness.application.orchestrator import (
    TOOLS_FORBIDDEN_MESSAGE,
    OrchestratorConfig,
    TurnOrchestrator,
    TurnOutcome,
    validate_client_options,
)
from agent_harness.application.plugin_loader import PluginLoader
from agent_harness.application.tool_dispatcher import (
    ToolDispatcher,
    ToolInvocationContext,
    ToolRegistry,
)
from agent_harness.application.turn_service import TurnService
from agent_harness.domain import (
    AuthContext,
    CapabilitySet,
    CheckpointPhase,
    DomainAgentInfo,
    NodeType,
    NotFoundError,
    PluginManifest,
    StreamEventType,
    ToolCallRecord,
    ToolDefinition,
    TurnStatus,
    ValidationError,
)
from agent_harness.domain.execution import A2ARequest, SandboxResult
from agent_harness.domain.llm import LLMMessage, LLMRequest, MessageRole
from agent_harness.domain.turn_plan import EMPTY_TURN_PLAN, TurnPlan, strip_directives
from agent_harness.ports.inbound import RunTurnCommand

PKG_ROOT = Path(agent_harness.__file__).parent

FIN = DomainAgentInfo("agent_alpha", "Alpha data")
OPS = DomainAgentInfo("agent_beta", "Beta data")
ALICE = AuthContext(
    user_id="alice",
    sso_token="tok-a",
    capabilities=CapabilitySet(
        domain_agents=(FIN, OPS),
        skills=frozenset({"charts"}),
        mcp_tools=frozenset({"kb_search", "mcp_lookup"}),
        scopes=frozenset({"employee"}),
    ),
)
BOB = AuthContext(
    user_id="bob",
    sso_token="tok-b",
    capabilities=CapabilitySet(mcp_tools=frozenset({"kb_search"})),
)

KB_FRAGMENT = "Use kb_search for company knowledge; cite the passages."
OPEN = {"type": "object", "properties": {}, "additionalProperties": True}


# =============================================================================== helpers


class PlanHook(PreRunHook):
    """A minimal consumer-side TurnPlanner: client_options["plan"] -> TurnPlan."""

    name = "TestPlanner"
    priority = 80

    def __init__(self) -> None:
        self.seen: list[Mapping[str, Any]] = []

    async def handle(self, ctx: HookContext) -> HookResult | None:
        options = ctx.get("client_options") or {}
        self.seen.append(dict(options))
        if "raw_plan" in options:
            return HookResult.modify(turn_plan=options["raw_plan"])
        plan = options.get("plan")
        if not plan:
            return None
        return HookResult.modify(turn_plan=TurnPlan.from_dict(plan))


class Recorder:
    """Tool handler recording the context each call received."""

    def __init__(self, reply: str = "ok") -> None:
        self.reply = reply
        self.ctxs: list[Any] = []

    async def __call__(self, ctx, args) -> str:
        self.ctxs.append(ctx)
        return self.reply


def plan_world(
    script=(), *, max_iterations: int = 25, allowed_models: frozenset[str] | None = None
):
    """``make_world`` plus a PluginLoader wired into a fresh orchestrator."""
    w = make_world(script, max_iterations=max_iterations)
    w.loader = PluginLoader(w.registry, w.hooks)
    w.kb = Recorder("kb-result")
    w.lookup = Recorder("lookup-result")
    w.loader.load(
        PluginManifest(
            "kb-plugin",
            "1.0.0",
            tools=(ToolDefinition("kb_search", "Search the knowledge base", OPEN),),
            prompt_fragment=KB_FRAGMENT,
        ),
        {"kb_search": w.kb},
        tool_grants=("kb_search",),
        parallel_safe=("kb_search",),
    )
    w.loader.load(
        PluginManifest(
            "lookup-plugin",
            "1.0.0",
            tools=(ToolDefinition("mcp_lookup", "Look something up", OPEN),),
            prompt_fragment="Use mcp_lookup for reference data.",
        ),
        {"mcp_lookup": w.lookup},
        tool_grants=("mcp_lookup",),
        parallel_safe=("mcp_lookup",),
    )
    w.planner = PlanHook()
    w.hooks.register(w.planner)
    w.orch = TurnOrchestrator(
        sessions=w.store,
        queue=w.queue,
        assembler=w.assembler,
        dispatcher=w.dispatcher,
        llm=w.llm,
        bus=w.bus,
        hooks=w.hooks,
        memory=w.mem,
        artifacts=w.arts,
        ingestion=w.ingestion,
        skills_provider=w.skills.list_effective_skills,
        config=OrchestratorConfig(max_iterations=max_iterations, allowed_models=allowed_models),
        prompt_fragments=w.loader.prompt_fragments,
    )
    return w


def tool_names(request) -> list[str]:
    return [t["name"] for t in request.tools]


def system_of(request) -> str:
    assert request.messages[0].role is MessageRole.SYSTEM
    return request.messages[0].content


async def run(w, auth=ALICE, text="hello", plan: Mapping[str, Any] | None = None, sid=None):
    if sid is None:
        sid = (await w.store.create_session(auth)).id
    options = {"plan": dict(plan)} if plan is not None else None
    result = await w.orch.run_turn(auth, sid, text, client_options=options)
    return sid, result


def done_payload(w) -> dict[str, Any]:
    return w.bus.of(StreamEventType.DONE)[-1].payload


# =============================================================================== 1. purity

BUSINESS_WORDS = re.compile(r"tkms|wiki|finance|confluence|jira|payroll|salary", re.IGNORECASE)
# pre-v0.2.1 data-contract values kept for backwards compatibility (not plan logic)
LEGACY_ALLOWLIST = {
    ("domain/artifact.py", 'TKMS = "tkms"'),
    ("application/tool_dispatcher.py", "DEFAULT_UNTRUSTED_TOOLS = frozenset("),
}


def test_zero_business_words_in_harness_core() -> None:
    bad: list[str] = []
    for layer in ("domain", "application", "ports"):
        for f in sorted((PKG_ROOT / layer).rglob("*.py")):
            rel = f.relative_to(PKG_ROOT).as_posix()
            for lineno, line in enumerate(f.read_text(encoding="utf-8").splitlines(), 1):
                if not BUSINESS_WORDS.search(line):
                    continue
                if any(rel == p and frag in line for p, frag in LEGACY_ALLOWLIST):
                    continue
                bad.append(f"{rel}:{lineno}: {line.strip()}")
    assert bad == []


def test_new_section18_modules_have_no_business_words_at_all() -> None:
    for rel in (
        "domain/turn_plan.py",
        "application/plugin_loader.py",
        "application/context_assembler.py",
        "application/orchestrator.py",
        "application/hook_bus.py",
    ):
        assert not BUSINESS_WORDS.search((PKG_ROOT / rel).read_text(encoding="utf-8")), rel


def test_turn_plan_module_is_pure_stdlib_plus_domain() -> None:
    tree = ast.parse((PKG_ROOT / "domain" / "turn_plan.py").read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            top = mod.split(".")[0]
            assert (
                mod.startswith("agent_harness.domain")
                or top in sys.stdlib_module_names
                or (top == "__future__")
            ), mod
        elif isinstance(node, ast.Import):
            for alias in node.names:
                assert alias.name.split(".")[0] in sys.stdlib_module_names, alias.name


# =============================================================================== 2. TurnPlan value object


def test_turn_plan_defaults_are_empty_and_frozen() -> None:
    plan = TurnPlan()
    assert plan.is_empty and plan == EMPTY_TURN_PLAN
    assert TurnPlan(disabled_tools=["a"]).disabled_tools == frozenset({"a"})
    with pytest.raises(AttributeError):
        plan.max_iterations = 3  # type: ignore[misc]
    p = TurnPlan(tool_params={"t": {"spaces": ["x"]}})
    with pytest.raises(TypeError):
        p.tool_params["t"]["spaces"] = ["y"]  # type: ignore[index]
    with pytest.raises(TypeError):
        p.tool_params["u"] = {}  # type: ignore[index]
    assert p.tool_params["t"]["spaces"] == ("x",)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"disabled_tools": "exec"},  # a bare string is not a collection of names
        {"disabled_agents": [""]},
        {"max_iterations": "5"},
        {"max_iterations": True},
        {"turn_directives": "be brief"},
        {"turn_directives": [1]},
        {"tool_params": {"t": "not-a-mapping"}},
        {"tool_params": ["t"]},
        {"a2a_metadata": {"": {}}},
        {"tool_params": {"t": {"v": object()}}},
        {"tool_params": {"t": {"v": float("nan")}}},
    ],
)
def test_turn_plan_rejects_malformed_values(kwargs) -> None:
    with pytest.raises(ValidationError):
        TurnPlan(**kwargs)


def test_turn_plan_strips_identity_keys_from_pass_through_params() -> None:
    plan = TurnPlan(
        tool_params={"t": {"user_id": "mallory", "q": {"sso_token": "x", "ok": 1}}},
        a2a_metadata={"agent_alpha": {"tenant_id": "other", "spaces": ["s"]}},
    )
    assert dict(plan.tool_params["t"]) == {"q": MappingProxyType({"ok": 1})}
    assert dict(plan.a2a_metadata["agent_alpha"]) == {"spaces": ("s",)}


def test_turn_plan_round_trips_and_audit_hides_values() -> None:
    plan = TurnPlan(
        disabled_tools={"b", "a"},
        model_override="m",
        max_iterations=3,
        turn_directives=("x",),
        tool_params={"t": {"spaces": ["secret-space"]}},
        a2a_metadata={"agent_alpha": {"spaces": ["s"]}},
    )
    data = plan.to_dict()
    assert json.loads(json.dumps(data)) == data
    assert TurnPlan.from_dict(data) == plan
    audit = plan.to_audit_dict()
    assert audit["disabled_tools"] == ["a", "b"] and audit["tool_params"] == ["t"]
    assert audit["turn_directives"] == 1 and "secret-space" not in json.dumps(audit)
    assert TurnPlan.coerce(None) is None and TurnPlan.coerce(plan) is plan
    assert TurnPlan.coerce({"max_iterations": 2}).max_iterations == 2
    with pytest.raises(ValidationError):
        TurnPlan.from_dict({"user_id": "x"})
    with pytest.raises(ValidationError):
        TurnPlan.coerce("disable everything")


# =============================================================================== 3. clamp (AAA: never escalates)


def test_clamp_narrows_capabilities_and_never_escalates() -> None:
    plan = TurnPlan(
        disabled_agents={"agent_alpha", "ghost_agent"},
        disabled_tools={"kb_search", "exec"},
        a2a_metadata={
            "agent_alpha": {"spaces": ["a"]},  # disabled -> dropped
            "agent_beta": {"spaces": ["b"]},
            "agent_gamma": {"spaces": ["g"]},  # never granted -> dropped
        },
        tool_params={"kb_search": {"spaces": ["x"]}, "mcp_lookup": {"k": 1}},
    )
    clamped, narrowed = plan.clamp(ALICE, hard_max_iterations=10)
    caps, orig = narrowed.capabilities, ALICE.capabilities
    assert [a.name for a in caps.domain_agents] == ["agent_beta"]
    assert caps.mcp_tools == frozenset({"mcp_lookup"})
    assert set(caps.domain_agents) <= set(orig.domain_agents)
    assert caps.mcp_tools <= orig.mcp_tools and caps.skills <= orig.skills
    assert caps.scopes <= orig.scopes
    # identity is untouched
    assert (narrowed.user_id, narrowed.sso_token) == (ALICE.user_id, ALICE.sso_token)
    assert set(clamped.a2a_metadata) == {"agent_beta"}
    assert set(clamped.tool_params) == {"mcp_lookup"}
    # a plan can never grant what AAA did not: Bob has no agents, the plan adds none
    _, bob = TurnPlan(a2a_metadata={"agent_alpha": {}}).clamp(BOB, hard_max_iterations=5)
    assert bob.capabilities.domain_agents == () and bob.capabilities == BOB.capabilities


@pytest.mark.parametrize(
    ("requested", "hard", "expected"),
    [(None, 25, None), (5, 25, 5), (100, 25, 25), (0, 25, 1), (-3, 25, 1), (7, 0, 1)],
)
def test_clamp_bounds_max_iterations(requested, hard, expected) -> None:
    clamped, _ = TurnPlan(max_iterations=requested).clamp(ALICE, hard_max_iterations=hard)
    assert clamped.max_iterations == expected


def test_clamp_model_allow_list_and_enum_knobs() -> None:
    plan = TurnPlan(
        model_override="gpt-evil",
        reasoning_effort="HIGH",
        first_iter_tool_choice="sometimes",
        turn_directives=tuple(f"d{i}" * 5_000 for i in range(20)),
    )
    c, _ = plan.clamp(ALICE, hard_max_iterations=5, allowed_models=frozenset({"m-small"}))
    assert c.model_override is None
    assert c.reasoning_effort == "high" and c.first_iter_tool_choice is None
    assert len(c.turn_directives) == 8 and all(len(d) <= 2_000 for d in c.turn_directives)
    ok, _ = TurnPlan(model_override="m-small").clamp(
        ALICE, hard_max_iterations=5, allowed_models=frozenset({"m-small"})
    )
    assert ok.model_override == "m-small"
    free, _ = TurnPlan(model_override="any").clamp(ALICE, hard_max_iterations=5)
    assert free.model_override == "any"
    with pytest.raises(ValidationError):
        TurnPlan().clamp(ALICE, hard_max_iterations="5")  # type: ignore[arg-type]


# =============================================================================== 4. hooks & plugins


async def test_hook_bus_skips_owned_fail_open_hooks_only() -> None:
    bus = HookBus()
    ran: list[str] = []

    def make(cls, name, policy=FailurePolicy.FAIL_OPEN):
        class H(cls):  # type: ignore[misc, valid-type]
            async def handle(self, ctx):
                ran.append(self.hook_name)

        h = H()
        h.name, h.failure_policy = name, policy
        return h

    bus.register(make(PostTurnHook, "soft"), owner="p1")
    bus.register(make(PostTurnHook, "hard", FailurePolicy.FAIL_CLOSED), owner="p1")
    bus.register(make(PostTurnHook, "other"), owner="p2")
    bus.register(make(PostTurnHook, "core"))
    bus.register(make(OnErrorHook, "cleanup"), owner="p1")
    await bus.dispatch(HookPoint.POST_TURN, ALICE, skip_owners=frozenset({"p1"}))
    assert ran == ["hard", "other", "core"]
    ran.clear()
    await bus.dispatch(HookPoint.ON_ERROR, ALICE, skip_owners=frozenset({"p1"}))
    assert ran == ["cleanup"]  # cleanup hooks always run
    assert bus.owner_of("soft") == "p1" and bus.owner_of("core") is None


def test_prompt_fragments_only_from_enabled_plugins() -> None:
    registry, hooks = ToolRegistry(), HookBus()
    loader = PluginLoader(registry, hooks)

    async def h(ctx, args):
        return "x"

    loader.load(
        PluginManifest("a", "1", tools=(ToolDefinition("kb_search", "d"),), prompt_fragment="A"),
        {"kb_search": h},
        tool_grants=("kb_search",),
    )
    loader.load(
        PluginManifest("b", "1", tools=(ToolDefinition("tool_b", "d"),), prompt_fragment="B"),
        {"tool_b": h},
    )
    loader.load(PluginManifest("c", "1", prompt_fragment="  C hook-only guidance "))
    loader.load(PluginManifest("d", "1", prompt_fragment="D", required_aaa_scope="secret-scope"))
    loader.load(PluginManifest("e", "1", prompt_fragment="   "))

    def frags(auth, plan=EMPTY_TURN_PLAN):
        clamped, narrowed = plan.clamp(auth, hard_max_iterations=5)
        visible = {
            t.name
            for t in registry.enabled_tools(
                narrowed,
                disabled_tools=clamped.disabled_tools,
                disabled_plugins=clamped.disabled_plugins,
            )
        }
        return loader.prompt_fragments(
            narrowed, visible_tools=visible, disabled_plugins=clamped.disabled_plugins
        )

    assert frags(ALICE) == [("a", "A"), ("b", "B"), ("c", "C hook-only guidance")]
    # the plugin's only tool is disabled -> its guidance disappears with the schema
    assert ("a", "A") not in frags(ALICE, TurnPlan(disabled_tools={"kb_search"}))
    # a disabled plugin (tools or hook-only) renders nothing
    assert frags(ALICE, TurnPlan(disabled_plugins={"b", "c"})) == [("a", "A")]
    # not granted by AAA (narrowed capabilities) -> hidden as well
    no_grant = ALICE.with_capabilities(CapabilitySet())
    assert ("a", "A") not in frags(no_grant)


async def test_disabled_plugin_hooks_are_skipped_for_the_turn_only() -> None:
    w = plan_world([say("one"), say("two")])
    seen: list[str] = []

    class Cite(PostTurnHook):
        name = "Cite"

        async def handle(self, ctx):
            seen.append(ctx.turn_id or "")
            return HookResult.modify(final_response=ctx.get("final_response") + " [1]")

    w.loader.load(PluginManifest("cite-plugin", "1.0.0", hooks=(Cite(),)))
    sid, r1 = await run(w, plan={"disabled_plugins": ["cite-plugin"]})
    assert r1.final_text == "one" and seen == []
    _, r2 = await run(w, sid=sid)
    assert r2.final_text == "two [1]" and len(seen) == 1


# =============================================================================== 5. dispatcher


async def test_disabled_tools_and_plugins_are_uncallable_and_not_suggested() -> None:
    registry = ToolRegistry()
    rec = Recorder()
    registry.register(ToolDefinition("kb_search", "d", OPEN), rec, plugin_id="kb")
    registry.register(ToolDefinition("kb_searcher", "d", OPEN), rec, plugin_id="other")
    dispatcher = ToolDispatcher(registry, HookBus())
    ctx = ToolInvocationContext(ALICE, "s", "t", "b", disabled_tools=frozenset({"kb_search"}))
    res = await dispatcher.dispatch(ctx, ToolCallRecord("1", "kb_search", {}))
    assert res.record.is_error and "unknown or unavailable tool 'kb_search'" in res.record.content
    assert "Did you mean 'kb_search'" not in res.record.content
    ctx2 = ToolInvocationContext(ALICE, "s", "t", "b", disabled_plugins=frozenset({"other"}))
    res2 = await dispatcher.dispatch(ctx2, ToolCallRecord("2", "kb_searcher", {}))
    assert res2.record.is_error and "kb_searcher'" in res2.record.content
    assert "Did you mean 'kb_searcher'" not in res2.record.content
    assert rec.ctxs == []
    ok = await dispatcher.dispatch(ctx2, ToolCallRecord("3", "kb_search", {}))
    assert not ok.record.is_error and len(rec.ctxs) == 1


async def test_tool_params_are_strictly_namespaced_per_tool() -> None:
    registry = ToolRegistry()
    a, b, c = Recorder("a"), Recorder("b"), Recorder("c")
    for name, handler in (("tool_a", a), ("tool_b", b), ("tool_c", c)):
        registry.register(ToolDefinition(name, "d", OPEN), handler, parallel_safe=True)
    dispatcher = ToolDispatcher(registry, HookBus())
    plan = TurnPlan(
        tool_params={"tool_a": {"spaces": ["A-only"]}, "tool_b": {"token": "B-secret"}},
        a2a_metadata={"agent_alpha": {"spaces": ["x"]}},
    )
    ctx = ToolInvocationContext(ALICE, "s", "t", "b", a2a_metadata=plan.a2a_metadata)
    await dispatcher.dispatch_batch(
        ctx,
        [ToolCallRecord(f"c{n}", n, {}) for n in ("tool_a", "tool_b", "tool_c")],
        tool_params=plan.tool_params,
    )
    assert dict(a.ctxs[0].tool_params) == {"spaces": ("A-only",)}
    assert dict(b.ctxs[0].tool_params) == {"token": "B-secret"}
    assert dict(c.ctxs[0].tool_params) == {}
    for rec in (a, b, c):  # no context ever carries another tool's parameters
        dumped = repr(dict(rec.ctxs[0].tool_params))
        assert ("B-secret" in dumped) == (rec is b) and ("A-only" in dumped) == (rec is a)
        assert rec.ctxs[0].tool_call_id
    assert dict(a.ctxs[0].a2a_metadata["agent_alpha"]) == {"spaces": ("x",)}
    # without a plan the contexts stay exactly as before
    await dispatcher.dispatch(
        ToolInvocationContext(ALICE, "s", "t", "b"), ToolCallRecord("z", "tool_a", {})
    )
    assert dict(a.ctxs[-1].tool_params) == {}


# =============================================================================== 6. orchestrator: visibility


async def test_planner_receives_client_options_and_hides_tools_agents_fragments() -> None:
    w = plan_world([say("baseline"), say("planned")])
    sid, _ = await run(w)
    base = w.llm.requests[0]
    assert {"kb_search", "mcp_lookup"} <= set(tool_names(base))
    assert KB_FRAGMENT in system_of(base) and "agent_alpha" in system_of(base)

    await run(
        w,
        sid=sid,
        plan={"disabled_tools": ["kb_search"], "disabled_agents": ["agent_alpha"]},
    )
    planned = w.llm.requests[1]
    assert w.planner.seen[-1] == {
        "plan": {"disabled_tools": ["kb_search"], "disabled_agents": ["agent_alpha"]}
    }
    assert "kb_search" not in tool_names(planned) and "mcp_lookup" in tool_names(planned)
    assert KB_FRAGMENT not in system_of(planned)  # guidance vanishes with the schema
    assert "agent_alpha" not in system_of(planned) and "agent_beta" in system_of(planned)
    audit = done_payload(w)["turn_plan"]
    assert audit["disabled_tools"] == ["kb_search"] and audit["disabled_agents"] == ["agent_alpha"]
    # the first (plan-less) turn reported no plan
    assert "turn_plan" not in w.bus.of(StreamEventType.DONE)[0].payload


async def test_hidden_tool_call_is_rejected_by_the_dispatcher() -> None:
    w = plan_world([calls(("c1", "kb_search", {"q": "x"})), say("done")])
    _, r = await run(w, plan={"disabled_tools": ["kb_search"]})
    assert r.outcome is TurnOutcome.COMPLETED and w.kb.ctxs == []
    results = [n for n in w.store.nodes.values() if n.node_type is NodeType.TOOL_RESULT]
    assert results and "unknown or unavailable tool 'kb_search'" in results[0].payload["content"]


async def test_tool_params_change_keeps_kv_prefix_identical() -> None:
    w = plan_world(
        [
            calls(("c1", "kb_search", {})),
            say("a"),
            calls(("c2", "kb_search", {})),
            say("b"),
            say("c"),
        ]
    )
    sid, _ = await run(w, plan={"tool_params": {"kb_search": {"spaces": ["s1", "s2", "s3"]}}})
    await run(w, sid=sid, plan={"tool_params": {"kb_search": {"spaces": ["s1", "s2"]}}})
    await run(w, sid=sid)  # no plan at all
    r = w.llm.requests
    assert system_of(r[0]) == system_of(r[2]) == system_of(r[4])
    assert r[0].tools == r[2].tools == r[4].tools
    fingerprints = {
        n.payload["frozen_context"]["fingerprint"]
        for n in w.store.nodes.values()
        if "frozen_context" in n.payload
    }
    assert len(fingerprints) == 1
    assert dict(w.kb.ctxs[0].tool_params) == {"spaces": ("s1", "s2", "s3")}
    assert dict(w.kb.ctxs[1].tool_params) == {"spaces": ("s1", "s2")}


async def test_prefix_fingerprint_matches_between_plan_and_no_plan() -> None:
    w = plan_world([say("x")])
    sid = (await w.store.create_session(ALICE)).id
    plain = await w.orch._prepare_prefix(ALICE, sid, None)
    _, narrowed = TurnPlan(tool_params={"kb_search": {"spaces": ["a"]}}).clamp(
        ALICE, hard_max_iterations=5
    )
    with_params = await w.orch._prepare_prefix(
        narrowed, sid, None, TurnPlan(tool_params={"kb_search": {"spaces": ["a"]}})
    )
    assert plain.fingerprint == with_params.fingerprint
    plan = TurnPlan(disabled_tools={"kb_search"})
    clamped, narrowed = plan.clamp(ALICE, hard_max_iterations=5)
    hidden = await w.orch._prepare_prefix(narrowed, sid, None, clamped)
    assert hidden.fingerprint != plain.fingerprint


async def test_turn_directives_are_tail_only_and_never_persisted() -> None:
    w = plan_world([calls(("c1", "mcp_lookup", {})), say("x"), say("y")])
    sid, _ = await run(w, plan={"turn_directives": ["Answer in one line."]})
    first, second = w.llm.requests[0], w.llm.requests[1]
    assert "Answer in one line." not in system_of(first)
    assert first.messages[-1].role is MessageRole.USER
    assert first.messages[-1].content.endswith(render_directives(["Answer in one line."]))
    # after the tool result the directive becomes a trailing message (prefix untouched)
    assert second.messages[-1].role is MessageRole.USER
    assert second.messages[-1].content == render_directives(["Answer in one line."])
    assert second.messages[-2].role is MessageRole.TOOL
    assert all(
        "Answer in one line." not in json.dumps(n.payload, default=str)
        for n in w.store.nodes.values()
    )
    await run(w, sid=sid)
    third = w.llm.requests[2]
    assert not any("turn_directives" in m.content for m in third.messages)
    assert system_of(third) == system_of(first)


# =============================================================================== 7. orchestrator: knobs


async def test_plan_max_iterations_overrides_and_is_capped_by_server_limit() -> None:
    loop = [calls((f"c{i}", "mcp_lookup", {})) for i in range(10)]
    w = plan_world([*loop, say("wrap-up")], max_iterations=6)
    _, r = await run(w, plan={"max_iterations": 2})
    assert r.outcome is TurnOutcome.MAX_ITERATIONS and len(w.lookup.ctxs) == 2
    assert done_payload(w)["turn_plan"]["max_iterations"] == 2

    w2 = plan_world([*loop, say("wrap-up")], max_iterations=3)
    _, r2 = await run(w2, plan={"max_iterations": 100})  # cannot exceed the server limit
    assert r2.outcome is TurnOutcome.MAX_ITERATIONS and len(w2.lookup.ctxs) == 3
    assert done_payload(w2)["turn_plan"]["max_iterations"] == 3


async def test_model_override_reasoning_effort_and_allow_list() -> None:
    w = plan_world([say("a"), say("b")], allowed_models=frozenset({"small-model"}))
    sid, _ = await run(w, plan={"model_override": "small-model", "reasoning_effort": "low"})
    req = w.llm.requests[0]
    assert req.model == "small-model" and req.reasoning_effort == "low"
    await run(w, sid=sid, plan={"model_override": "expensive-model"})
    assert w.llm.requests[1].model is None  # not allow-listed: dropped


async def test_first_iter_tool_choice_applies_to_first_step_only() -> None:
    w = plan_world([calls(("c1", "mcp_lookup", {})), say("x")])
    await run(w, plan={"first_iter_tool_choice": "required"})
    assert w.llm.requests[0].tool_choice == "required"
    assert w.llm.requests[1].tool_choice is None
    assert w.llm.requests[0].tools == w.llm.requests[1].tools  # schema kept (KV cache)


async def test_chat_only_tool_choice_none_rejects_stray_tool_calls() -> None:
    w = plan_world([calls(("c1", "mcp_lookup", {})), say("plain answer")])
    _, r = await run(w, plan={"first_iter_tool_choice": "none", "max_iterations": 1})
    assert w.llm.requests[0].tool_choice == "none"
    assert w.lookup.ctxs == []  # the stray call never ran
    results = [n for n in w.store.nodes.values() if n.node_type is NodeType.TOOL_RESULT]
    assert results[0].payload["content"] == TOOLS_FORBIDDEN_MESSAGE
    assert r.outcome is TurnOutcome.MAX_ITERATIONS and r.final_text == "plain answer"


async def test_invalid_turn_plan_from_a_hook_fails_closed() -> None:
    w = plan_world([say("never")])
    sid = (await w.store.create_session(ALICE)).id
    with pytest.raises(ValidationError, match="invalid turn_plan"):
        await w.orch.run_turn(
            ALICE, sid, "hi", client_options={"raw_plan": {"disabled_tools": "kb_search"}}
        )
    assert w.llm.requests == []
    assert (await w.store.get_session(ALICE, sid)).status is TurnStatus.IDLE


@pytest.mark.parametrize(
    ("options", "message"),
    [
        (["not", "a", "dict"], "must be an object"),
        ({"blob": "x" * 20_000}, "exceeds"),
        ({"nested": {"user_id": "mallory"}}, "identity"),
        ({"bad": float("inf")}, "JSON"),
    ],
)
async def test_client_options_are_validated(options, message) -> None:
    w = plan_world([say("never")])
    sid = (await w.store.create_session(ALICE)).id
    with pytest.raises(ValidationError, match=message):
        await w.orch.run_turn(ALICE, sid, "hi", client_options=options)
    assert w.llm.requests == [] and w.planner.seen == []


# =============================================================================== 8. require_hitl_tools


async def _gated_world(*after):
    w = plan_world(
        [
            calls(
                ("c1", "mcp_lookup", {}),
                ("c2", "exec", {"code": "print(1)"}),
                ("c3", "kb_search", {}),
            ),
            *after,
        ]
    )
    w.sandbox.scripted = SandboxResult(0, "1\n")
    sid, r = await run(
        w,
        plan={"require_hitl_tools": ["exec"], "disabled_agents": ["agent_alpha"]},
        text="run it",
    )
    return w, sid, r


async def test_require_hitl_tool_suspends_before_execution_then_runs_on_approval() -> None:
    w, sid, r = await _gated_world(say("all done"))
    assert r.outcome is TurnOutcome.WAITING_HITL
    assert len(w.lookup.ctxs) == 1  # the call BEFORE the gate ran
    assert w.sandbox.requests == [] and w.kb.ctxs == []  # gated call + later ones held
    prompt = w.bus.of(StreamEventType.HITL_PROMPT)[-1].payload
    assert prompt["kind"] == "tool_approval" and prompt["tool_call_id"] == "c2"
    assert [c["tool_name"] for c in prompt["tool_calls"]] == ["exec", "kb_search"]
    ckpt = await w.store.get_latest_checkpoint(ALICE, sid)
    assert ckpt.phase is CheckpointPhase.AWAITING_TOOLS and ckpt.extra["awaiting_hitl"] == "c2"
    assert ckpt.extra["turn_plan"]["require_hitl_tools"] == ["exec"]
    assert (await w.store.get_session(ALICE, sid)).status is TurnStatus.WAITING_HITL

    done = await w.orch.submit_hitl_response(ALICE, sid, r.turn_id, "approve")
    assert done.outcome is TurnOutcome.COMPLETED and done.final_text == "all done"
    assert len(w.sandbox.requests) == 1 and len(w.kb.ctxs) == 1
    # the plan survives the suspension: agent_alpha is still hidden after resuming
    assert "agent_alpha" not in system_of(w.llm.requests[-1])
    msgs = w.llm.requests[-1].messages
    tool_ids = [m.tool_call_id for m in msgs if m.role is MessageRole.TOOL]
    assert tool_ids == ["c1", "c2", "c3"]  # pairing intact, approval node not projected
    assert done_payload(w)["turn_plan"]["require_hitl_tools"] == ["exec"]


@pytest.mark.parametrize("answer", ["reject", "no thanks", "please don't"])
async def test_rejected_or_unclear_approval_never_runs_the_tool(answer) -> None:
    w, sid, r = await _gated_world(say("ok, I will not run it"))
    done = await w.orch.submit_hitl_response(ALICE, sid, r.turn_id, answer)
    assert done.outcome is TurnOutcome.COMPLETED
    assert w.sandbox.requests == [] and w.kb.ctxs == []
    results = {
        n.payload["tool_call_id"]: n.payload
        for n in w.store.nodes.values()
        if n.node_type is NodeType.TOOL_RESULT
    }
    assert results["c2"]["is_error"] and "REJECTED" in results["c2"]["content"]
    assert answer in results["c2"]["content"] or answer == "reject"


async def test_cancelled_approval_cancels_the_turn() -> None:
    w, sid, r = await _gated_world()
    done = await w.orch.submit_hitl_response(ALICE, sid, r.turn_id, "cancel")
    assert done.outcome is TurnOutcome.CANCELLED and w.sandbox.requests == []
    assert (await w.store.get_session(ALICE, sid)).status is TurnStatus.IDLE


async def test_approval_is_tenant_isolated() -> None:
    w, sid, r = await _gated_world(say("x"))
    with pytest.raises(NotFoundError):  # a foreign session looks like a missing one
        await w.orch.submit_hitl_response(BOB, sid, r.turn_id, "approve")
    assert w.sandbox.requests == []


# =============================================================================== 9. tenants & plumbing


async def test_one_tenants_plan_never_affects_another() -> None:
    w = plan_world([say("a"), say("b")])
    await run(w, ALICE, plan={"disabled_tools": ["mcp_lookup"], "max_iterations": 1})
    await run(w, BOB)
    alice_req, bob_req = w.llm.requests
    assert "mcp_lookup" not in tool_names(alice_req)
    assert "kb_search" in tool_names(bob_req)  # Bob's own grant, unaffected
    assert "mcp_lookup" not in tool_names(bob_req)  # never granted to Bob anyway
    assert "turn_plan" not in done_payload(w)


async def test_turn_service_and_http_body_forward_client_options() -> None:
    captured: dict[str, Any] = {}

    class Orch:
        async def run_turn(self, auth, session_id, content, **kwargs):
            captured.update(kwargs)
            return None

    store = FakeSessionStore()
    service = TurnService(Orch(), store, queue=None)  # type: ignore[arg-type]
    sid = (await store.create_session(ALICE)).id
    await service.start_turn(
        ALICE, RunTurnCommand(sid, "hi", client_options={"mode": "fast", "tkms_spaces": []})
    )
    await asyncio.sleep(0)  # let the background task start
    assert captured["client_options"] == {"mode": "fast", "tkms_spaces": []}
    with pytest.raises(ValidationError):
        await service.start_turn(ALICE, RunTurnCommand(sid, "hi", client_options={"user_id": "x"}))

    body = RunTurnRequest(session_id="s1", user_message="hi", client_options={"mode": "deep"})
    assert body.client_options == {"mode": "deep"}
    assert RunTurnRequest(session_id="s1", user_message="hi").client_options == {}
    with pytest.raises(ValueError):
        RunTurnRequest(session_id="s1", user_message="hi", client_options={"x": "y" * 20_000})
    with pytest.raises(ValueError):
        RunTurnRequest(session_id="s1", user_message="hi", client_options="fast")  # type: ignore[arg-type]


def test_validate_client_options_normalises() -> None:
    assert validate_client_options(None) == {}
    assert validate_client_options({"a": (1, 2)}) == {"a": [1, 2]}


async def test_a2a_client_forwards_scoped_metadata_without_overriding_transport_keys() -> None:
    bodies: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return httpx.Response(500)

    client = GoogleA2AClientAdapter(
        httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        agent_directory={"agent_alpha": "http://alpha/a2a"},
    )
    req = A2ARequest(
        "agent_alpha",
        "q",
        "sess-1",
        "turn-1",
        "req-1",
        metadata={"spaces": ["s1"], "session_id": "forged", "upload_ticket": "forged"},
    )
    rpc = client._rpc(req)
    meta = rpc["params"]["metadata"]
    assert meta["spaces"] == ["s1"] and meta["session_id"] == "sess-1"
    assert "upload_ticket" not in meta and meta["turn_id"] == "turn-1"
    plain = client._rpc(A2ARequest("agent_alpha", "q", "sess-1", "turn-1", "req-2"))
    assert plain["params"]["metadata"] == {"session_id": "sess-1", "turn_id": "turn-1"}


async def test_mock_domain_agent_receives_only_its_metadata() -> None:
    from agent_harness.adapters.mocks.mock_aaa import MOCK_DOMAIN_AGENTS

    auth = ALICE.with_capabilities(
        CapabilitySet(domain_agents=(MOCK_DOMAIN_AGENTS["finance_agent"],))
    )
    mock = MockDomainA2AClientAdapter(FakeArtifactStore())

    async def sink(event):
        return None

    res = await mock.call_agent(
        auth,
        A2ARequest("finance_agent", "q", "s", "t", "r1", metadata={"spaces": ["fy2026"]}),
        thinking_sink=sink,
    )
    assert mock.received_metadata["r1"] == {"spaces": ["fy2026"]}
    assert "scoped to: fy2026" in res.content
    res2 = await mock.call_agent(
        auth, A2ARequest("finance_agent", "q", "s", "t", "r2"), thinking_sink=sink
    )
    assert mock.received_metadata["r2"] == {} and "scoped to" not in res2.content


async def test_mock_tkms_spaces_filter() -> None:
    tkms = MockTKMSAdapter()
    auth = AuthContext(user_id="u1", capabilities=CapabilitySet(scopes=frozenset({"finance"})))
    everything = await tkms.search(auth, "policy leave travel revenue vpn", top_k=10)
    assert {c.space for c in everything.chunks} >= {"policy:general", "policy:hr"}
    only = await tkms.search(
        auth, "policy leave travel revenue vpn", top_k=10, spaces=["policy:hr"]
    )
    assert only.chunks and {c.space for c in only.chunks} == {"policy:hr"}
    none = await tkms.search(auth, "policy leave travel", top_k=10, spaces=[])
    assert none.chunks == ()


async def test_mock_llm_honours_tool_choice_none_and_ignores_directives() -> None:
    llm = MockLLMAdapter()
    req = LLMRequest(
        messages=(
            LLMMessage(MessageRole.SYSTEM, "sys"),
            LLMMessage(
                MessageRole.USER, "search the policy\n\n" + render_directives(["Be brief."])
            ),
        ),
        tools=({"name": "search_tkms", "description": "d", "parameters": OPEN},),
        tool_choice="none",
    )
    response = await llm.complete(ALICE, req)
    assert response.tool_calls == () and response.content == "Mock answer: search the policy"
    assert strip_directives("q\n\n" + render_directives(["x"])) == "q"
    scripted = MockLLMAdapter(
        script=[MockTurn(text="t", tool_calls=(ToolCallRecord("c", "x", {}),))]
    )
    assert (await scripted.complete(ALICE, req)).tool_calls == ()


def test_context_assembler_renders_fragments_after_base_prompt() -> None:
    asm = ContextAssembler(FakeSessionStore(), base_system_prompt="BASE")
    prefix = asm.render_prefix(
        ALICE, memory_snapshot="", prompt_fragments=[("z", "Zed."), ("a", "Ay."), ("e", " ")]
    )
    assert prefix.system_prompt.startswith("BASE\n\n## Tool guidance\nAy.\n\nZed.")
    assert asm.render_prefix(ALICE, memory_snapshot="").system_prompt.startswith(
        "BASE\n\n## Available"
    )
