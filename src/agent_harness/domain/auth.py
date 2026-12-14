"""Unforgeable caller identity (spec §9, defence line 1).

``AuthContext`` is created exclusively by inbound adapters after verifying the
SSO token. It is frozen; ``user_id`` must never be sourced from a request body or
from LLM tool arguments.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from agent_harness.domain.errors import AuthenticationError

_MAX_USER_ID_LEN = 128  # matches VARCHAR(128) in migrations/001_initial_schema.sql
_USER_ID_RE = re.compile(r"^[A-Za-z0-9._@:\-]+$")


def validate_user_id(user_id: object) -> str:
    """Return ``user_id`` if it is a safe, non-empty identifier, else raise."""
    if not isinstance(user_id, str) or not user_id:
        raise AuthenticationError("user_id must be a non-empty string")
    if len(user_id) > _MAX_USER_ID_LEN:
        raise AuthenticationError(f"user_id exceeds {_MAX_USER_ID_LEN} characters")
    if not _USER_ID_RE.fullmatch(user_id):
        raise AuthenticationError("user_id contains forbidden characters")
    return user_id


@dataclass(frozen=True, slots=True)
class DomainAgentInfo:
    """A Domain Agent the caller is allowed to invoke via A2A (from AAA + agent_config)."""

    name: str
    description: str
    agent_card_url: str = ""
    aaa_resource_id: str | None = None


@dataclass(frozen=True, slots=True)
class CapabilitySet:
    """Least-privilege grants resolved from AAA for one request (defence line 2)."""

    domain_agents: tuple[DomainAgentInfo, ...] = ()
    skills: frozenset[str] = frozenset()
    mcp_tools: frozenset[str] = frozenset()
    scopes: frozenset[str] = frozenset()

    def allows_agent(self, name: str) -> bool:
        return any(agent.name == name for agent in self.domain_agents)

    def allows_skill(self, name: str) -> bool:
        return name in self.skills

    def allows_tool(self, name: str) -> bool:
        return name in self.mcp_tools

    def has_scope(self, scope: str | None) -> bool:
        return scope is None or scope in self.scopes


@dataclass(frozen=True, slots=True)
class AuthContext:
    """Immutable verified identity propagated through every port call."""

    user_id: str
    sso_token: str = field(default="", repr=False)
    capabilities: CapabilitySet = field(default_factory=CapabilitySet)
    department: str | None = None
    request_id: str | None = None

    def __post_init__(self) -> None:
        validate_user_id(self.user_id)

    def with_capabilities(self, capabilities: CapabilitySet) -> AuthContext:
        """Return a copy with resolved AAA grants (identity is never changed)."""
        return AuthContext(
            user_id=self.user_id,
            sso_token=self.sso_token,
            capabilities=capabilities,
            department=self.department,
            request_id=self.request_id,
        )
