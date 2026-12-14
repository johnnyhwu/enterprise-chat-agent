"""Regression tests for v0.5.1 Path-Aware Runtime Capability Delta (<runtime_update>).

Covers:
1. Steady-state zero overhead (Turn 1 and unchanged Turn 2 emit no ``runtime_update``).
2. All 5 generic dimensions: ``tools``, ``agents``, ``skills``, ``tool_params``, ``a2a_metadata``
   (both UI TurnPlan toggles and AAA permission changes), verifying DB ``text`` stays clean
   while the LLM receives ``<runtime_update>`` after the previous turn's assistant reply.
3. Defense-in-depth: ``omitted_params`` excluded, sensitive keys redacted, long lists truncated.
4. Session Tree branching (Edit-and-Fork) compares strictly against the active branch.
5. Aborted / cancelled turns and guardrail-blocked turns never swallow a capability delta.
6. Compaction alignment: transcript includes ``<runtime_update>``, ``COMPACTION`` stores hidden
   ``capability_snapshot`` without duplicating it into ``summary`` text, and post-compaction
   toggles diff cleanly against the compaction baseline.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from test_m2_application_and_tools import make_world, say

from agent_harness.adapters.outbound.compaction_std import (
    SUMMARY_SYSTEM_PROMPT,
    NonDestructiveCompactionAdapter,
)
from agent_harness.application.context_assembler import nodes_to_messages
from agent_harness.application.hook_bus import HookContext, HookResult, PreRunHook
from agent_harness.application.orchestrator import TurnOutcome
from agent_harness.application.runtime_delta import (
    CAPABILITY_SNAPSHOT_KEY,
    RUNTIME_UPDATE_KEY,
    RUNTIME_UPDATE_OPEN,
    build_capability_snapshot,
    compute_runtime_update,
    find_previous_snapshot,
)
from agent_harness.domain.auth import AuthContext, CapabilitySet, DomainAgentInfo
from agent_harness.domain.llm import FinishReason, LLMRequest, LLMResponse
from agent_harness.domain.session import NodeType, SessionNode
from agent_harness.domain.skill import SkillDefinition, SkillScope, ToolDefinition
from agent_harness.domain.turn_plan import TurnPlan

WIKI_AGENT = DomainAgentInfo(name="wiki_agent", description="Searches internal wiki")
FINANCE_AGENT = DomainAgentInfo(name="finance_agent", description="Queries finance metrics")


class _DynamicPlanner(PreRunHook):
    """Generic TurnPlanner test double driven by ``client_options``."""

    name = "dynamic_planner"

    async def handle(self, ctx: HookContext) -> HookResult:
        opts = ctx.payload.get("client_options") or {}
        if opts.get("block_me"):
            return HookResult.short_circuit(
                "policy",
                value="Blocked by guardrail.",
                context_summary="User query was blocked by policy.",
            )
        plan = TurnPlan(
            disabled_tools=frozenset(opts.get("disabled_tools", ())),
            disabled_agents=frozenset(opts.get("disabled_agents", ())),
            tool_params=opts.get("tool_params", {}),
            a2a_metadata=opts.get("a2a_metadata", {}),
        )
        return HookResult.modify(turn_plan=plan)


def _auth(
    *,
    agents: tuple[DomainAgentInfo, ...] = (WIKI_AGENT, FINANCE_AGENT),
    skills: frozenset[str] = frozenset({"chart_skill", "table_skill"}),
    tools: frozenset[str] = frozenset({"search_docs"}),
) -> AuthContext:
    return AuthContext(
        user_id="alice",
        sso_token="tok-alice",
        capabilities=CapabilitySet(
            domain_agents=agents,
            skills=skills,
            mcp_tools=tools,
        ),
    )


def _search_tool() -> ToolDefinition:
    return ToolDefinition(
        name="search_docs",
        description="Search documents",
        parameters_schema={"type": "object", "properties": {"query": {"type": "string"}}},
        omitted_params=frozenset({"internal_flag"}),
    )


async def _noop_handler(_ctx: Any, _args: Mapping[str, Any]) -> str:
    return "ok"


# --------------------------------------------------------------------------- unit tests


def test_first_turn_and_identical_snapshots_produce_no_update() -> None:
    snap = build_capability_snapshot(
        tools=("read_file", "search_docs"),
        agents=("wiki_agent",),
        skills=("chart_skill",),
        tool_params={"search_docs": {"spaces": ["A"]}},
    )
    assert compute_runtime_update(None, snap) is None
    assert compute_runtime_update(snap, snap) is None


def test_sensitive_keys_redacted_omitted_excluded_and_long_lists_truncated() -> None:
    prev = build_capability_snapshot(
        tools=("search_docs",),
        tool_params={"search_docs": {"spaces": ["A"]}},
    )
    curr = build_capability_snapshot(
        tools=("search_docs",),
        tool_params={
            "search_docs": {
                "spaces": [f"S{i}" for i in range(200)],
                "internal_flag": "hidden-val",
                "service_api_key": "sk-super-secret-123",
                "webhook_secret": "whsec_top_secret",
            }
        },
        omitted_tool_params={"search_docs": frozenset({"internal_flag"})},
    )
    snap_dict = curr.to_dict()
    assert "internal_flag" not in snap_dict["tool_params"]["search_docs"]
    assert snap_dict["tool_params"]["search_docs"]["service_api_key"] == "<redacted>"
    assert snap_dict["tool_params"]["search_docs"]["webhook_secret"] == "<redacted>"

    update = compute_runtime_update(prev, curr)
    assert update is not None
    assert "sk-super-secret-123" not in update
    assert "whsec_top_secret" not in update
    assert "hidden-val" not in update
    assert "+190 more" in update
    assert "service_api_key=<updated>" in update


def test_find_previous_snapshot_skips_aborted_turns_and_uses_compaction_fallback() -> None:
    s1 = build_capability_snapshot(agents=()).to_dict()
    s2 = build_capability_snapshot(agents=("wiki_agent",)).to_dict()
    path = [
        SessionNode(
            id="u1",
            session_id="s",
            node_type=NodeType.USER,
            payload={"text": "q1", "turn_id": "t1", CAPABILITY_SNAPSHOT_KEY: s1},
        ),
        SessionNode(
            id="a1",
            session_id="s",
            parent_id="u1",
            node_type=NodeType.ASSISTANT,
            payload={"text": "no wiki", "turn_id": "t1"},
        ),
        SessionNode(
            id="u2",
            session_id="s",
            parent_id="a1",
            node_type=NodeType.USER,
            payload={"text": "q2", "turn_id": "t2", CAPABILITY_SNAPSHOT_KEY: s2},
        ),
        SessionNode(
            id="a2",
            session_id="s",
            parent_id="u2",
            node_type=NodeType.ASSISTANT,
            payload={"text": "", "turn_id": "t2", "cancelled": True},
        ),
    ]
    found = find_previous_snapshot(path)
    assert found is not None
    assert found.agents == ()  # skipped aborted t2, kept completed t1

    # When only a compaction node remains with a stored baseline snapshot
    comp_only = [
        SessionNode(
            id="c1",
            session_id="s",
            node_type=NodeType.COMPACTION,
            payload={"summary": "sum", CAPABILITY_SNAPSHOT_KEY: s2},
        )
    ]
    found_comp = find_previous_snapshot(comp_only)
    assert found_comp is not None
    assert found_comp.agents == ("wiki_agent",)


# --------------------------------------------------------------------------- orchestrator E2E


async def test_toggle_agent_off_to_on_and_param_change_injects_runtime_update() -> None:
    auth = _auth()
    world = make_world(
        [
            say("I do not have access to wiki_agent."),
            say("I still cannot? No, now I see wiki_agent is enabled!"),
            say("No changes on turn 3."),
            say("Updated spaces and metadata acknowledged."),
        ]
    )
    world.registry.register(
        _search_tool(), _noop_handler, plugin_id="docs", requires_tool_grant=True
    )
    world.hooks.register(_DynamicPlanner(), owner="planner")
    session = await world.store.create_session(auth, title="toggle-test")

    # Turn 1: wiki_agent disabled, search_docs spaces=["A"]
    r1 = await world.orch.run_turn(
        auth,
        session.id,
        "Check wiki for Q3 roadmap",
        client_options={
            "disabled_agents": ["wiki_agent"],
            "tool_params": {"search_docs": {"spaces": ["A"]}},
            "a2a_metadata": {"finance_agent": {"fiscal_year": 2025}},
        },
    )
    assert r1.outcome is TurnOutcome.COMPLETED
    # Turn 1 must NOT inject <runtime_update>
    req1_user = [m for m in world.llm.requests[0].messages if m.role.value == "user"][-1]
    assert RUNTIME_UPDATE_OPEN not in req1_user.content

    # Turn 2: user enables wiki_agent in UI
    r2 = await world.orch.run_turn(
        auth,
        session.id,
        "Now check wiki for Q3 roadmap",
        client_options={
            "disabled_agents": [],
            "tool_params": {"search_docs": {"spaces": ["A"]}},
            "a2a_metadata": {"finance_agent": {"fiscal_year": 2025}},
        },
    )
    assert r2.outcome is TurnOutcome.COMPLETED
    req2 = world.llm.requests[1]
    # Assistant denial from Turn 1 precedes Turn 2 user message containing <runtime_update>
    assert req2.messages[-2].role.value == "assistant"
    assert "do not have access" in req2.messages[-2].content
    assert RUNTIME_UPDATE_OPEN in req2.messages[-1].content
    assert "Newly enabled domain agents: wiki_agent" in req2.messages[-1].content

    # Stored DB text remains clean (no <runtime_update> mixed into payload["text"])
    path = await world.store.get_active_path(auth, session.id)
    user_nodes = [n for n in path if n.node_type is NodeType.USER]
    assert user_nodes[1].payload["text"] == "Now check wiki for Q3 roadmap"
    assert RUNTIME_UPDATE_KEY in user_nodes[1].payload

    # Turn 3: identical options -> zero runtime_update
    r3 = await world.orch.run_turn(
        auth,
        session.id,
        "Any other details?",
        client_options={
            "disabled_agents": [],
            "tool_params": {"search_docs": {"spaces": ["A"]}},
            "a2a_metadata": {"finance_agent": {"fiscal_year": 2025}},
        },
    )
    assert r3.outcome is TurnOutcome.COMPLETED
    assert RUNTIME_UPDATE_OPEN not in world.llm.requests[2].messages[-1].content

    # Turn 4: change tool_params + a2a_metadata + disable finance_agent
    r4 = await world.orch.run_turn(
        auth,
        session.id,
        "Re-check with expanded spaces",
        client_options={
            "disabled_agents": ["finance_agent"],
            "tool_params": {"search_docs": {"spaces": ["A", "B", "C"]}},
            "a2a_metadata": {"wiki_agent": {"report_spaces": ["A", "B"]}},
        },
    )
    assert r4.outcome is TurnOutcome.COMPLETED
    req4_last = world.llm.requests[3].messages[-1].content
    assert "Newly disabled domain agents: finance_agent" in req4_last
    assert "Updated parameters for tool 'search_docs'" in req4_last
    assert "Updated parameters for domain agent 'wiki_agent'" in req4_last


async def test_aaa_skill_revocation_triggers_runtime_update_without_ui_options() -> None:
    skills = [
        SkillDefinition(
            id="s1",
            name="chart_skill",
            scope=SkillScope.OFFICIAL,
            version="1.0",
            description="Charts",
        ),
        SkillDefinition(
            id="s2",
            name="table_skill",
            scope=SkillScope.OFFICIAL,
            version="1.0",
            description="Tables",
        ),
    ]

    async def skills_provider(_auth: AuthContext) -> list[SkillDefinition]:
        return skills

    world = make_world([say("Chart done"), say("Table only")])
    world.orch._skills_provider = skills_provider  # noqa: SLF001
    auth_full = _auth(skills=frozenset({"chart_skill", "table_skill"}))
    auth_revoked = _auth(skills=frozenset({"table_skill"}))
    session = await world.store.create_session(auth_full, title="aaa-skill-test")

    await world.orch.run_turn(auth_full, session.id, "Make a chart")
    await world.orch.run_turn(auth_revoked, session.id, "Make another chart")

    req2_last = world.llm.requests[1].messages[-1].content
    assert "Newly disabled skills: chart_skill" in req2_last


async def test_branch_fork_and_guardrail_blocked_turn_preserve_accurate_diff() -> None:
    auth = _auth()
    world = make_world(
        [
            say("Turn 1 no wiki"),
            say("Turn 2 wiki enabled"),
            say("Forked from Turn 1 still no wiki"),
            say("Turn 3 after guardrail block still sees wiki enabled"),
        ]
    )
    world.hooks.register(_DynamicPlanner(), owner="planner")
    session = await world.store.create_session(auth, title="branch-guardrail-test")

    # Turn 1: wiki disabled
    await world.orch.run_turn(
        auth, session.id, "Q1", client_options={"disabled_agents": ["wiki_agent"]}
    )
    path1 = await world.store.get_active_path(auth, session.id)
    turn1_leaf = path1[-1].id

    # Turn 2: wiki enabled on main branch
    await world.orch.run_turn(auth, session.id, "Q2", client_options={"disabled_agents": []})
    assert "Newly enabled domain agents: wiki_agent" in world.llm.requests[1].messages[-1].content

    # Edit-and-Fork from Turn 1 with wiki STILL disabled -> must NOT see Turn 2's wiki_agent!
    await world.orch.run_turn(
        auth,
        session.id,
        "Q2 forked",
        parent_node_id=turn1_leaf,
        client_options={"disabled_agents": ["wiki_agent"]},
    )
    assert RUNTIME_UPDATE_OPEN not in world.llm.requests[2].messages[-1].content

    # Guardrail-blocked turn with wiki enabled -> must NOT swallow delta for Turn 3!
    blocked = await world.orch.run_turn(
        auth,
        session.id,
        "bad query",
        client_options={"block_me": True, "disabled_agents": []},
    )
    assert blocked.outcome is TurnOutcome.BLOCKED

    # Next normal turn with wiki enabled -> compares against Turn 1 (disabled) and emits update!
    await world.orch.run_turn(auth, session.id, "Q3", client_options={"disabled_agents": []})
    assert "Newly enabled domain agents: wiki_agent" in world.llm.requests[3].messages[-1].content


async def test_compaction_transcript_includes_runtime_update_and_preserves_hidden_baseline() -> (
    None
):
    assert "<runtime_update>" in SUMMARY_SYSTEM_PROMPT
    auth = _auth()

    class _CompLLM:
        def __init__(self) -> None:
            self.requests: list[LLMRequest] = []

        async def complete(self, _auth: AuthContext, request: LLMRequest) -> LLMResponse:
            self.requests.append(request)
            return LLMResponse(
                content=(
                    "## Goal\nCheck wiki\n\n## Constraints\n- None\n\n## Progress\n- Wiki enabled\n\n"
                    "## Key Decisions\n- Use wiki\n\n## Active Artifacts\n- None\n\n## Next Steps\n- Continue"
                ),
                finish_reason=FinishReason.STOP,
            )

    comp_llm = _CompLLM()
    adapter = NonDestructiveCompactionAdapter(llm=comp_llm, keep_recent_tokens=10)

    s1 = build_capability_snapshot(agents=()).to_dict()
    s2 = build_capability_snapshot(agents=("wiki_agent",)).to_dict()
    upd = compute_runtime_update(
        build_capability_snapshot(agents=()), build_capability_snapshot(agents=("wiki_agent",))
    )
    assert upd is not None

    path = [
        SessionNode(
            id="u1",
            session_id="s",
            node_type=NodeType.USER,
            payload={"text": "First question " * 20, "turn_id": "t1", CAPABILITY_SNAPSHOT_KEY: s1},
        ),
        SessionNode(
            id="a1",
            session_id="s",
            parent_id="u1",
            node_type=NodeType.ASSISTANT,
            payload={"text": "No wiki available " * 20, "turn_id": "t1"},
        ),
        SessionNode(
            id="u2",
            session_id="s",
            parent_id="a1",
            node_type=NodeType.USER,
            payload={
                "text": "Second question " * 20,
                "turn_id": "t2",
                CAPABILITY_SNAPSHOT_KEY: s2,
                RUNTIME_UPDATE_KEY: upd,
            },
        ),
        SessionNode(
            id="a2",
            session_id="s",
            parent_id="u2",
            node_type=NodeType.ASSISTANT,
            payload={"text": "Used wiki successfully", "turn_id": "t2"},
        ),
    ]

    comp_node = await adapter.compact(auth, "s", path)
    # 1. Compaction LLM received <runtime_update> in its transcript
    comp_prompt = comp_llm.requests[0].messages[-1].content
    assert RUNTIME_UPDATE_OPEN in comp_prompt
    assert "Newly enabled domain agents: wiki_agent" in comp_prompt
    # 2. COMPACTION payload preserves machine-only capability_snapshot
    assert comp_node.payload[CAPABILITY_SNAPSHOT_KEY]["agents"] == ["wiki_agent"]
    # 3. Summary text does NOT inject a redundant static capability list
    assert RUNTIME_UPDATE_OPEN not in comp_node.payload["summary"]

    # 4. After compacting away u1/u2, next turn disabling wiki_agent diffs against comp_node
    post_comp_path = [comp_node]
    prev_after = find_previous_snapshot(post_comp_path)
    assert prev_after is not None
    assert prev_after.agents == ("wiki_agent",)
    next_upd = compute_runtime_update(prev_after, build_capability_snapshot(agents=()))
    assert next_upd is not None
    assert "Newly disabled domain agents: wiki_agent" in next_upd

    # 5. Split-turn projection: nodes_to_messages emits <runtime_update> at most once per USER node
    msgs = nodes_to_messages([path[2], path[3]])
    assert msgs[0].content.count(RUNTIME_UPDATE_OPEN) == 1
