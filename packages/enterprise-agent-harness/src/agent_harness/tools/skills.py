"""load_skill: progressive disclosure of SKILL.md bodies (spec §7.2)."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from agent_harness.domain.errors import NotFoundError
from agent_harness.domain.skill import SkillScope, ToolDefinition
from agent_harness.ports.storage import SkillRegistryPort
from agent_harness.tools.base import BuiltinTool, ToolContext, ToolOutput, error, req_str, schema


class SkillTools:
    def __init__(self, registry: SkillRegistryPort) -> None:
        self._registry = registry

    async def load_skill(self, ctx: ToolContext, args: Mapping[str, Any]) -> ToolOutput:
        name = req_str(args, "name", max_len=128)
        caps = ctx.auth.capabilities
        try:
            skill = await self._registry.load_skill(ctx.auth, name)
        except NotFoundError:
            return error(f"skill not available: {name}")
        # A user's own skills are always theirs; shared layers need an AAA grant.
        own = skill.scope is SkillScope.USER and skill.owner_id == ctx.auth.user_id
        if skill.scope is SkillScope.USER and not own:
            return error(f"skill not available: {name}")
        if not own and not caps.allows_skill(skill.name):
            return error(f"skill not available: {name}")
        header = f"# Skill: {skill.name} (v{skill.version}, {skill.scope})\n\n"
        scripts = (
            "\n\nAttached scripts: " + ", ".join(skill.script_refs) if skill.script_refs else ""
        )
        return ToolOutput(
            content=header + skill.markdown_body + scripts,
            metadata={"skill_id": skill.id, "skill_version": skill.version},
        )

    def tools(self) -> list[BuiltinTool]:
        return [
            BuiltinTool(
                ToolDefinition(
                    "load_skill",
                    "Load the full instructions of one of the skills listed in the system prompt.",
                    schema({"name": {"type": "string"}}, ["name"]),
                ),
                self.load_skill,
                parallel_safe=True,
            )
        ]
