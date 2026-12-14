"""Optional Auto-Review PreToolHook plugin template (Phase 2, spec §21.1).

Reviews non-read-only tool calls via a pluggable second-model reviewer callable before
execution. Disabled by default; enable in one line when introducing enterprise write tools.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from typing import Any

from agent_harness.application.hook_bus import FailurePolicy, HookContext, HookResult, PreToolHook
from agent_harness.domain.skill import PluginManifest, ToolSideEffect

__all__ = ["AUTO_REVIEW_PLUGIN_ID", "AutoReviewHook", "AutoReviewPlugin", "AutoReviewer"]

AUTO_REVIEW_PLUGIN_ID = "auto_review_plugin"

#: Reviewer callback: ``(tool_name, side_effect, arguments) -> (approved: bool, reason: str)``
AutoReviewer = Callable[[str, str, Mapping[str, Any]], Awaitable[tuple[bool, str]]]


class AutoReviewHook(PreToolHook):
    """Fail-closed PreToolHook reviewing non-read-only tool calls via a secondary reviewer."""

    name = "auto_review"
    priority = 150
    failure_policy = FailurePolicy.FAIL_CLOSED

    def __init__(self, reviewer: AutoReviewer) -> None:
        self._reviewer = reviewer

    async def handle(self, ctx: HookContext) -> HookResult | None:
        side_effect = str(ctx.get("side_effect", ToolSideEffect.READ_ONLY.value))
        if side_effect == ToolSideEffect.READ_ONLY.value:
            return HookResult.allow()
        tool_name = str(ctx.get("tool_name", ""))
        arguments = ctx.get("arguments") or {}
        approved, reason = await self._reviewer(tool_name, side_effect, arguments)
        if not approved:
            return HookResult.short_circuit(
                reason=reason or f"Auto-review rejected {tool_name}",
                value=f"Tool call blocked by auto-review: {reason or 'policy violation'}",
            )
        return HookResult.allow()


class AutoReviewPlugin:
    """Pluggable Auto-Review plugin template (disabled by default)."""

    plugin_id = AUTO_REVIEW_PLUGIN_ID

    def __init__(self, reviewer: AutoReviewer) -> None:
        self._hook = AutoReviewHook(reviewer)
        self.manifest = PluginManifest(
            plugin_id=AUTO_REVIEW_PLUGIN_ID,
            version="0.4.0",
            hooks=(self._hook,),
        )
        self.handlers: dict[str, Any] = {}
