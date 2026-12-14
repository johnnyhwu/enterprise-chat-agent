"""Generic per-turn execution plan (spec §18).

A ``TurnPlan`` is a small, immutable set of *generic* knobs a consumer-side
``TurnPlanner`` (a ``PreRunHook``) derives from UI ``client_options``. The core never
interprets business vocabulary: it only knows tools, agents, plugins, models,
iteration limits and namespaced pass-through parameters.

Security: :meth:`TurnPlan.clamp` is the single gate between a plan and execution. The
effective ``CapabilitySet`` it returns is always a subset of the AAA grants (a plan can
only *narrow* permissions), ``max_iterations`` is bounded by the server limit, a model
override must be allow-listed, and identity-looking keys are stripped from every
pass-through mapping (identity only ever comes from ``AuthContext``).
"""

from __future__ import annotations

import math
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from types import MappingProxyType
from typing import Any

from agent_harness.domain.auth import AuthContext, CapabilitySet
from agent_harness.domain.errors import ValidationError

__all__ = [
    "ALLOWED_REASONING_EFFORTS",
    "ALLOWED_TOOL_CHOICES",
    "DIRECTIVES_CLOSE",
    "DIRECTIVES_OPEN",
    "EMPTY_TURN_PLAN",
    "TurnPlan",
    "strip_directives",
]

#: delimiters of the tail-only per-turn directive block (see ``ContextAssembler``)
DIRECTIVES_OPEN = "<turn_directives>"
DIRECTIVES_CLOSE = "</turn_directives>"

ALLOWED_TOOL_CHOICES = frozenset({"auto", "none", "required"})
ALLOWED_REASONING_EFFORTS = frozenset({"minimal", "low", "medium", "high"})
MAX_DIRECTIVES = 8
MAX_DIRECTIVE_CHARS = 2_000
MAX_NAME_CHARS = 128
_MAX_DEPTH = 8
_IDENTITY_KEYS = frozenset(
    {"user_id", "userid", "user", "auth", "auth_context", "sso_token", "owner_id", "tenant_id"}
)


def _identity_key(key: str) -> str:
    """Case / separator-insensitive key form: ``tenantId`` / ``user-id`` -> ``tenantid`` / ``userid``."""
    return re.sub(r"[^a-z0-9]", "", key.lower())


_NORMALIZED_IDENTITY_KEYS = frozenset(_identity_key(k) for k in _IDENTITY_KEYS)


def _names(value: Any, label: str) -> frozenset[str]:
    if value is None:
        return frozenset()
    if isinstance(value, str) or not isinstance(value, Iterable):
        raise ValidationError(f"TurnPlan.{label} must be a collection of names")
    out: set[str] = set()
    for item in value:
        if not isinstance(item, str) or not item.strip() or len(item) > MAX_NAME_CHARS:
            raise ValidationError(f"TurnPlan.{label} contains an invalid name")
        out.add(item.strip())
    return frozenset(out)


def _opt_str(value: Any, label: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or len(value) > MAX_NAME_CHARS:
        raise ValidationError(f"TurnPlan.{label} must be a short string")
    return value.strip() or None


def _scrub(value: Any, depth: int = 0) -> Any:
    """Deep-freeze JSON-like data, dropping identity-looking keys at any depth."""
    if depth > _MAX_DEPTH:
        raise ValidationError("TurnPlan parameters are nested too deeply")
    if isinstance(value, Mapping):
        return MappingProxyType(
            {
                str(k): _scrub(v, depth + 1)
                for k, v in value.items()
                if _identity_key(str(k)) not in _NORMALIZED_IDENTITY_KEYS
            }
        )
    if isinstance(value, list | tuple):
        return tuple(_scrub(v, depth + 1) for v in value)
    if isinstance(value, set | frozenset):
        return tuple(sorted((_scrub(v, depth + 1) for v in value), key=repr))
    if value is None or isinstance(value, str | bool | int):
        return value
    if isinstance(value, float) and math.isfinite(value):
        return value
    raise ValidationError(f"unsupported TurnPlan parameter value of type {type(value).__name__}")


def _namespaced(value: Any, label: str) -> Mapping[str, Mapping[str, Any]]:
    if value is None:
        return MappingProxyType({})
    if not isinstance(value, Mapping):
        raise ValidationError(f"TurnPlan.{label} must map a name to a parameter object")
    out: dict[str, Mapping[str, Any]] = {}
    for name, params in value.items():
        if not isinstance(name, str) or not name or len(name) > MAX_NAME_CHARS:
            raise ValidationError(f"TurnPlan.{label} has an invalid key")
        if not isinstance(params, Mapping):
            raise ValidationError(f"TurnPlan.{label}[{name!r}] must be an object")
        out[name] = _scrub(params)
    return MappingProxyType(out)


def strip_directives(text: str) -> str:
    """Remove a rendered directive block from a message (for engines / test doubles)."""
    start = text.find(DIRECTIVES_OPEN)
    if start < 0:
        return text
    end = text.find(DIRECTIVES_CLOSE, start)
    tail = text[end + len(DIRECTIVES_CLOSE) :] if end >= 0 else ""
    return (text[:start] + tail).strip()


def _thaw(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {k: _thaw(v) for k, v in value.items()}
    if isinstance(value, tuple):
        return [_thaw(v) for v in value]
    return value


@dataclass(frozen=True, slots=True)
class TurnPlan:
    """Immutable, business-agnostic knobs for ONE turn (spec §18.2)."""

    disabled_tools: frozenset[str] = frozenset()
    disabled_agents: frozenset[str] = frozenset()
    disabled_plugins: frozenset[str] = frozenset()
    model_override: str | None = None
    reasoning_effort: str | None = None
    first_iter_tool_choice: str | None = None
    max_iterations: int | None = None
    require_hitl_tools: frozenset[str] = frozenset()
    turn_directives: tuple[str, ...] = ()
    #: per-tool pass-through parameters: ``{tool_name: {...}}`` (a tool only sees its own)
    tool_params: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)
    #: per-Domain-Agent A2A metadata: ``{agent_name: {...}}`` (an agent only sees its own)
    a2a_metadata: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in ("disabled_tools", "disabled_agents", "disabled_plugins", "require_hitl_tools"):
            object.__setattr__(self, name, _names(getattr(self, name), name))
        for name in ("model_override", "reasoning_effort", "first_iter_tool_choice"):
            object.__setattr__(self, name, _opt_str(getattr(self, name), name))
        mi = self.max_iterations
        if mi is not None and (isinstance(mi, bool) or not isinstance(mi, int)):
            raise ValidationError("TurnPlan.max_iterations must be an integer")
        directives = self.turn_directives
        if isinstance(directives, str) or not isinstance(directives, Iterable):
            raise ValidationError("TurnPlan.turn_directives must be a sequence of strings")
        cleaned: list[str] = []
        for d in directives:
            if not isinstance(d, str):
                raise ValidationError("TurnPlan.turn_directives must be a sequence of strings")
            if d.strip():
                cleaned.append(d.strip())
        object.__setattr__(self, "turn_directives", tuple(cleaned))
        object.__setattr__(self, "tool_params", _namespaced(self.tool_params, "tool_params"))
        object.__setattr__(self, "a2a_metadata", _namespaced(self.a2a_metadata, "a2a_metadata"))

    # ------------------------------------------------------------------ queries
    @property
    def is_empty(self) -> bool:
        return self == EMPTY_TURN_PLAN

    def params_for_tool(self, tool_name: str) -> Mapping[str, Any]:
        return self.tool_params.get(tool_name, MappingProxyType({}))

    def metadata_for_agent(self, agent_name: str) -> Mapping[str, Any]:
        return self.a2a_metadata.get(agent_name, MappingProxyType({}))

    def tool_enabled(self, tool_name: str) -> bool:
        return tool_name not in self.disabled_tools

    # ------------------------------------------------------------------ the gate
    def clamp(
        self,
        auth: AuthContext,
        *,
        hard_max_iterations: int,
        allowed_models: frozenset[str] | None = None,
    ) -> tuple[TurnPlan, AuthContext]:
        """Return ``(effective_plan, narrowed_auth)``.

        ``narrowed_auth.capabilities`` is ``auth.capabilities`` minus the disabled
        Domain Agents and tools: it can never contain a grant ``auth`` lacks.
        """
        if isinstance(hard_max_iterations, bool) or not isinstance(hard_max_iterations, int):
            raise ValidationError("hard_max_iterations must be an integer")
        hard = max(1, hard_max_iterations)
        caps = auth.capabilities
        narrowed_caps = CapabilitySet(
            domain_agents=tuple(
                a for a in caps.domain_agents if a.name not in self.disabled_agents
            ),
            skills=caps.skills,
            mcp_tools=frozenset(t for t in caps.mcp_tools if t not in self.disabled_tools),
            scopes=caps.scopes,
        )
        narrowed = auth.with_capabilities(narrowed_caps)

        max_iter = self.max_iterations
        if max_iter is not None:
            max_iter = min(max(1, max_iter), hard)
        model = self.model_override
        if model is not None and allowed_models is not None and model not in allowed_models:
            model = None
        effort = self.reasoning_effort
        if effort is not None and effort.lower() not in ALLOWED_REASONING_EFFORTS:
            effort = None
        choice = self.first_iter_tool_choice
        if choice is not None and choice.lower() not in ALLOWED_TOOL_CHOICES:
            choice = None
        directives = tuple(d[:MAX_DIRECTIVE_CHARS] for d in self.turn_directives[:MAX_DIRECTIVES])
        tool_params = {
            name: params
            for name, params in self.tool_params.items()
            if name not in self.disabled_tools
        }
        a2a = {
            name: meta
            for name, meta in self.a2a_metadata.items()
            if narrowed_caps.allows_agent(name)
        }
        clamped = replace(
            self,
            max_iterations=max_iter,
            model_override=model,
            reasoning_effort=effort.lower() if effort else None,
            first_iter_tool_choice=choice.lower() if choice else None,
            turn_directives=directives,
            tool_params=tool_params,
            a2a_metadata=a2a,
        )
        return clamped, narrowed

    # ------------------------------------------------------------------ (de)serialisation
    def to_audit_dict(self) -> dict[str, Any]:
        """Compact, value-free summary for observability and the ``DONE`` event."""
        return {
            "disabled_tools": sorted(self.disabled_tools),
            "disabled_agents": sorted(self.disabled_agents),
            "disabled_plugins": sorted(self.disabled_plugins),
            "model_override": self.model_override,
            "reasoning_effort": self.reasoning_effort,
            "first_iter_tool_choice": self.first_iter_tool_choice,
            "max_iterations": self.max_iterations,
            "require_hitl_tools": sorted(self.require_hitl_tools),
            "turn_directives": len(self.turn_directives),
            "tool_params": sorted(self.tool_params),
            "a2a_metadata": sorted(self.a2a_metadata),
        }

    def to_dict(self) -> dict[str, Any]:
        """Lossless JSON-safe form (persisted in checkpoints so HITL resumes keep the plan)."""
        return {
            "disabled_tools": sorted(self.disabled_tools),
            "disabled_agents": sorted(self.disabled_agents),
            "disabled_plugins": sorted(self.disabled_plugins),
            "model_override": self.model_override,
            "reasoning_effort": self.reasoning_effort,
            "first_iter_tool_choice": self.first_iter_tool_choice,
            "max_iterations": self.max_iterations,
            "require_hitl_tools": sorted(self.require_hitl_tools),
            "turn_directives": list(self.turn_directives),
            "tool_params": _thaw(self.tool_params),
            "a2a_metadata": _thaw(self.a2a_metadata),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> TurnPlan:
        if not isinstance(data, Mapping):
            raise ValidationError("a TurnPlan must be an object")
        known = set(cls.__dataclass_fields__)
        unknown = set(data) - known
        if unknown:
            raise ValidationError(f"unknown TurnPlan fields {sorted(unknown)}")
        kwargs: dict[str, Any] = dict(data)
        if "turn_directives" in kwargs and isinstance(kwargs["turn_directives"], list):
            kwargs["turn_directives"] = tuple(kwargs["turn_directives"])
        return cls(**kwargs)

    @classmethod
    def coerce(cls, value: Any) -> TurnPlan | None:
        """``None`` → ``None``; a ``TurnPlan`` as-is; a mapping via :meth:`from_dict`."""
        if value is None:
            return None
        if isinstance(value, TurnPlan):
            return value
        if isinstance(value, Mapping):
            return cls.from_dict(value)
        raise ValidationError(f"turn_plan must be a TurnPlan, not {type(value).__name__}")


EMPTY_TURN_PLAN = TurnPlan()
