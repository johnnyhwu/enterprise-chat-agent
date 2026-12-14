"""Layered skill registry and declarative plugin manifest (spec §4.2, §7.2)."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from agent_harness.domain.errors import ValidationError


class SkillScope(StrEnum):
    OFFICIAL = "official"
    DEPARTMENT = "department"
    USER = "user"


# Higher value wins when the same skill name exists in several layers.
_SCOPE_PRECEDENCE = {SkillScope.OFFICIAL: 0, SkillScope.DEPARTMENT: 1, SkillScope.USER: 2}


@dataclass(frozen=True, slots=True)
class SkillDefinition:
    id: str
    name: str
    scope: SkillScope
    version: str
    description: str
    markdown_body: str = ""
    owner_id: str | None = None
    aaa_resource_id: str | None = None
    base_skill_id: str | None = None
    base_version: str | None = None
    script_refs: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.scope, SkillScope):
            object.__setattr__(self, "scope", SkillScope(self.scope))
        if (self.scope is SkillScope.USER) != (self.owner_id is not None):
            raise ValidationError("owner_id is required for, and only for, user-scope skills")


def resolve_layered_skills(skills: Iterable[SkillDefinition]) -> dict[str, SkillDefinition]:
    """Overlay official < department < user by name (spec §7.2)."""
    effective: dict[str, SkillDefinition] = {}
    for skill in skills:
        current = effective.get(skill.name)
        if current is None or _SCOPE_PRECEDENCE[skill.scope] > _SCOPE_PRECEDENCE[current.scope]:
            effective[skill.name] = skill
    return effective


class ToolSideEffect(StrEnum):
    """Side-effect classification for durable replay safety (spec §21.3)."""

    READ_ONLY = "read_only"
    IDEMPOTENT_WRITE = "idempotent_write"
    NON_IDEMPOTENT_WRITE = "non_idempotent_write"


@dataclass(frozen=True, slots=True)
class ToolDefinition:
    """Declarative tool schema. Parameters MUST NOT include ``user_id`` (defence line 1)."""

    name: str
    description: str
    parameters_schema: Mapping[str, Any] = field(default_factory=dict)
    requires_confirmation: bool = False
    side_effect: ToolSideEffect = ToolSideEffect.READ_ONLY
    #: Mark true for tools returning external / untrusted content to auto-fence outputs.
    untrusted_output: bool = False
    #: Optional set of run modes (e.g. ``{"background"}``) where this tool is visible.
    #: ``None`` means visible in all run modes.
    allowed_run_modes: frozenset[str] | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.side_effect, ToolSideEffect):
            object.__setattr__(self, "side_effect", ToolSideEffect(self.side_effect))
        props = self.parameters_schema.get("properties", {}) if self.parameters_schema else {}
        if "user_id" in props:
            raise ValidationError("tool schemas must never accept user_id")


@dataclass(frozen=True, slots=True)
class McpServerConfig:
    name: str
    url: str
    forward_sso_token: bool = True


@dataclass(frozen=True, slots=True)
class PluginManifest:
    plugin_id: str
    version: str
    skills: tuple[SkillDefinition, ...] = ()
    tools: tuple[ToolDefinition, ...] = ()
    mcp_servers: tuple[McpServerConfig, ...] = ()
    hooks: tuple[object, ...] = ()  # application-layer hook instances (opaque to the domain)
    required_aaa_scope: str | None = None
    #: operating guidance rendered into the system prompt only while the plugin is enabled
    #: for the turn (its tools visible); it travels with the tools it describes (spec §18).
    prompt_fragment: str | None = None
