"""``TurnPlanner``: translate UI ``client_options`` into a generic ``TurnPlan`` (spec §18).

All business vocabulary (TKMS spaces, Domain Agent spaces, chat modes, approval policy,
answer styles) lives HERE, in the consumer. The harness only receives the generic
``TurnPlan`` knobs and clamps them against the caller's AAA grants, so a client option
can only ever *narrow* what the user may do.

Supported ``client_options`` (every key optional; absent / ``null`` = no change):

``tkms_spaces: list[str]``
    ``[]`` hides ``search_tkms`` (and its prompt guidance). A non-empty list restricts the
    search to those spaces via ``tool_params["search_tkms"]["spaces"]``; if the caller's
    AAA scopes carry ``tkms:<space>`` grants, the list is intersected with them (an empty
    intersection hides the tool). Changing a non-empty selection keeps the prompt prefix
    byte-identical (KV-cache friendly).
``disabled_agents: list[str]``
    Domain Agents removed from the prompt and from ``call_agent`` for this turn.
``wiki_spaces`` / ``finance_spaces: list[str]``
    Per-agent data spaces: ``[]`` disables the agent, a non-empty list is forwarded to it
    as A2A metadata ``{"spaces": [...]}`` (only that agent ever sees it).
``mode: "standard" | "fast" | "deep" | "chat_only"``
    Iteration budget / reasoning effort presets (unknown values behave like standard).
``require_exec_approval: bool``
    ``true`` suspends every ``exec`` call for human approval before it runs.
``response_style: "default" | "concise" | "executive"``
    Adds a tail-only answer-style directive (never part of the cached prefix).

Malformed values for the *narrowing* options are rejected (the hook is fail-closed), so a
broken client can never silently widen the data sources a user deselected.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from typing import Any

from agent_harness.application.hook_bus import FailurePolicy, HookContext, HookResult, PreRunHook
from agent_harness.domain.auth import AuthContext
from agent_harness.domain.errors import ValidationError
from agent_harness.domain.skill import PluginManifest
from agent_harness.domain.turn_plan import TurnPlan

__all__ = [
    "AGENT_SPACE_OPTIONS",
    "MODE_PRESETS",
    "RESPONSE_STYLE_DIRECTIVES",
    "DataSourceAndModePlannerHook",
    "TurnPlannerPlugin",
    "build_turn_plan",
]

SEARCH_TKMS = "search_tkms"
EXEC_TOOL = "exec"
SOURCE_REFERENCE_PLUGIN = "source-reference"
TKMS_SCOPE_PREFIX = "tkms:"
MAX_SPACES = 50
MAX_SPACE_CHARS = 128

#: client option -> Domain Agent whose data spaces it selects
AGENT_SPACE_OPTIONS: Mapping[str, str] = {
    "wiki_spaces": "wiki_agent",
    "finance_spaces": "finance_agent",
}

MODE_PRESETS: Mapping[str, Mapping[str, Any]] = {
    "standard": {},
    "fast": {
        "max_iterations": 5,
        "reasoning_effort": "low",
        "disabled_plugins": frozenset({SOURCE_REFERENCE_PLUGIN}),
    },
    "deep": {"max_iterations": 25, "reasoning_effort": "high"},
    "chat_only": {
        "max_iterations": 1,
        "first_iter_tool_choice": "none",
        "disabled_plugins": frozenset({SOURCE_REFERENCE_PLUGIN}),
    },
}

RESPONSE_STYLE_DIRECTIVES: Mapping[str, str] = {
    "default": "",
    "concise": ("Answer concisely: at most 5 short bullet points or about 120 words, no preamble."),
    "executive": (
        "Write for an executive audience: open with a one-line bottom line, then at most 3 "
        "bullet points with the key figures, and end with one recommended next step."
    ),
}


def _string_list(options: Mapping[str, Any], key: str) -> list[str] | None:
    """``None`` when absent / null; otherwise a de-duplicated list of non-empty strings."""
    value = options.get(key)
    if value is None:
        return None
    if not isinstance(value, list | tuple):
        raise ValidationError(f"client_options.{key} must be a list of strings")
    if len(value) > MAX_SPACES:
        raise ValidationError(f"client_options.{key} has too many entries")
    out: list[str] = []
    for item in value:
        if not isinstance(item, str) or not item.strip() or len(item) > MAX_SPACE_CHARS:
            raise ValidationError(f"client_options.{key} must contain non-empty strings")
        if item.strip() not in out:
            out.append(item.strip())
    return out


def _granted_tkms_spaces(auth: AuthContext) -> frozenset[str]:
    return frozenset(
        s[len(TKMS_SCOPE_PREFIX) :]
        for s in auth.capabilities.scopes
        if s.startswith(TKMS_SCOPE_PREFIX) and len(s) > len(TKMS_SCOPE_PREFIX)
    )


def build_turn_plan(
    options: Mapping[str, Any],
    auth: AuthContext,
    *,
    agent_space_options: Mapping[str, str] = AGENT_SPACE_OPTIONS,
) -> TurnPlan:
    """Pure translation ``client_options`` -> ``TurnPlan`` (clamping happens in the core)."""
    if not isinstance(options, Mapping):
        raise ValidationError("client_options must be an object")
    disabled_tools: set[str] = set()
    disabled_agents: set[str] = set()
    disabled_plugins: set[str] = set()
    tool_params: dict[str, dict[str, Any]] = {}
    a2a_metadata: dict[str, dict[str, Any]] = {}
    knobs: dict[str, Any] = {}
    directives: list[str] = []

    # ---- data sources: TKMS
    spaces = _string_list(options, "tkms_spaces")
    if spaces is not None:
        granted = _granted_tkms_spaces(auth)
        if granted:
            spaces = [s for s in spaces if s in granted]
        if spaces:
            tool_params[SEARCH_TKMS] = {"spaces": spaces}
        else:
            disabled_tools.add(SEARCH_TKMS)

    # ---- data sources: Domain Agents
    disabled_agents.update(_string_list(options, "disabled_agents") or ())
    for key, agent in agent_space_options.items():
        agent_spaces = _string_list(options, key)
        if agent_spaces is None:
            continue
        if agent_spaces:
            a2a_metadata[agent] = {"spaces": agent_spaces}
        else:
            disabled_agents.add(agent)
    for agent in disabled_agents:
        a2a_metadata.pop(agent, None)

    # ---- execution mode
    mode = options.get("mode")
    preset = MODE_PRESETS.get(mode, {}) if isinstance(mode, str) else {}
    for name, value in preset.items():
        if name == "disabled_plugins":
            disabled_plugins.update(value)
        else:
            knobs[name] = value

    # ---- approval policy
    approval = options.get("require_exec_approval")
    if approval is not None and not isinstance(approval, bool):
        raise ValidationError("client_options.require_exec_approval must be a boolean")
    require_hitl = {EXEC_TOOL} if approval else set()

    # ---- answer style (tail-only directive: the cached prefix never changes)
    style = options.get("response_style")
    if isinstance(style, str) and RESPONSE_STYLE_DIRECTIVES.get(style):
        directives.append(RESPONSE_STYLE_DIRECTIVES[style])

    return TurnPlan(
        disabled_tools=frozenset(disabled_tools),
        disabled_agents=frozenset(disabled_agents),
        disabled_plugins=frozenset(disabled_plugins),
        require_hitl_tools=frozenset(require_hitl),
        turn_directives=tuple(directives),
        tool_params=tool_params,
        a2a_metadata=a2a_metadata,
        **knobs,
    )


def merge_plans(base: TurnPlan, extra: TurnPlan) -> TurnPlan:
    """Combine two plans: restrictions are unioned, ``extra`` wins for scalar knobs."""
    return replace(
        base,
        disabled_tools=base.disabled_tools | extra.disabled_tools,
        disabled_agents=base.disabled_agents | extra.disabled_agents,
        disabled_plugins=base.disabled_plugins | extra.disabled_plugins,
        require_hitl_tools=base.require_hitl_tools | extra.require_hitl_tools,
        model_override=extra.model_override or base.model_override,
        reasoning_effort=extra.reasoning_effort or base.reasoning_effort,
        first_iter_tool_choice=extra.first_iter_tool_choice or base.first_iter_tool_choice,
        max_iterations=_min_opt(base.max_iterations, extra.max_iterations),
        turn_directives=base.turn_directives + extra.turn_directives,
        tool_params={**base.tool_params, **extra.tool_params},
        a2a_metadata={**base.a2a_metadata, **extra.a2a_metadata},
    )


def _min_opt(a: int | None, b: int | None) -> int | None:
    values = [v for v in (a, b) if v is not None]
    return min(values) if values else None


class DataSourceAndModePlannerHook(PreRunHook):
    """PRE_RUN (priority 80, after the input guardrail): ``client_options`` -> ``TurnPlan``."""

    name = "DataSourceAndModePlannerHook"
    priority = 80
    failure_policy = FailurePolicy.FAIL_CLOSED

    def __init__(self, *, agent_space_options: Mapping[str, str] = AGENT_SPACE_OPTIONS) -> None:
        self._agent_space_options = dict(agent_space_options)

    async def handle(self, ctx: HookContext) -> HookResult | None:
        options = ctx.get("client_options") or {}
        if not options:
            return None
        plan = build_turn_plan(options, ctx.auth, agent_space_options=self._agent_space_options)
        existing = TurnPlan.coerce(ctx.get("turn_plan"))
        if existing is not None:
            plan = merge_plans(existing, plan)
        if plan.is_empty:
            return None
        return HookResult.modify(turn_plan=plan)


class TurnPlannerPlugin:
    """Hook-only plugin registering :class:`DataSourceAndModePlannerHook`."""

    plugin_id = "turn-planner"

    def __init__(self, hook: DataSourceAndModePlannerHook | None = None) -> None:
        self.hook = hook or DataSourceAndModePlannerHook()
        self.manifest = PluginManifest(
            plugin_id=self.plugin_id, version="1.0.0", hooks=(self.hook,)
        )
        self.handlers: dict[str, Any] = {}
