"""Layered skill registry and declarative plugin manifest (spec §4.2, §7.2)."""

from __future__ import annotations

import re
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from types import MappingProxyType
from typing import Any

from agent_harness.domain.errors import ValidationError

_IDENTITY_PARAM_KEYS = frozenset(
    {"user_id", "userid", "user", "auth", "auth_context", "sso_token", "owner_id", "tenant_id"}
)


def _norm_param_key(key: str) -> str:
    return re.sub(r"[^a-z0-9]", "", key.lower())


_NORMALIZED_IDENTITY_PARAM_KEYS = frozenset(_norm_param_key(k) for k in _IDENTITY_PARAM_KEYS)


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
    #: Parameter keys stripped from the LLM JSON schema and dropped if supplied by the model.
    omitted_params: frozenset[str] = frozenset()
    #: Static/bound parameter values hidden from the LLM JSON schema and injected at runtime.
    bound_params: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.side_effect, ToolSideEffect):
            object.__setattr__(self, "side_effect", ToolSideEffect(self.side_effect))
        if not isinstance(self.omitted_params, frozenset):
            object.__setattr__(self, "omitted_params", frozenset(self.omitted_params))
        if not isinstance(self.bound_params, Mapping):
            raise ValidationError("bound_params must be a mapping")
        for key in self.bound_params:
            if not isinstance(key, str) or not key:
                raise ValidationError("bound_params keys must be non-empty strings")
            if _norm_param_key(key) in _NORMALIZED_IDENTITY_PARAM_KEYS:
                raise ValidationError(f"bound_params must never carry identity field {key!r}")
        object.__setattr__(self, "bound_params", MappingProxyType(dict(self.bound_params)))
        props = self.parameters_schema.get("properties", {}) if self.parameters_schema else {}
        if "user_id" in props:
            raise ValidationError("tool schemas must never accept user_id")

    def llm_parameters_schema(self, extra_hidden: Collection[str] = ()) -> dict[str, Any]:
        """Return a JSON Schema copy with omitted, bound, and ``extra_hidden`` keys pruned."""
        base = (
            dict(self.parameters_schema)
            if self.parameters_schema
            else {"type": "object", "properties": {}}
        )
        hidden = set(self.omitted_params) | set(self.bound_params) | set(extra_hidden)
        if not hidden:
            return base
        props = base.get("properties")
        if isinstance(props, Mapping):
            base["properties"] = {k: v for k, v in props.items() if k not in hidden}
        required = base.get("required")
        if isinstance(required, list | tuple):
            kept_req = [r for r in required if r not in hidden]
            if kept_req:
                base["required"] = kept_req
            else:
                base.pop("required", None)
        return base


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
