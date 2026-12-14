"""SSO bearer-token verification for the Backend BFF (spec §2.1 #1, §9 defence line 1).

The BFF is the only component that turns an inbound credential into an
``AuthContext``. Identity is taken **exclusively** from the verified token:
``user_id`` values in request bodies, query strings or LLM tool arguments are never
consulted.

Phase 1 ships a :class:`DemoTokenVerifier` (mock SSO, spec §12.1) that accepts the
three demo personas plus ``bearer:<user_id>`` tokens for load tests. A production
OIDC/JWT verifier only has to satisfy :class:`TokenVerifier`.
"""

from __future__ import annotations

import hmac
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Protocol, runtime_checkable

from fastapi import Request

from agent_harness.domain.auth import AuthContext, CapabilitySet, validate_user_id
from agent_harness.domain.common import new_id
from agent_harness.domain.errors import AuthenticationError, HarnessError
from agent_harness.ports.governance import PermissionPort

MAX_TOKEN_CHARS = 4096
BEARER_USER_PREFIX = "bearer:"


@dataclass(frozen=True, slots=True)
class Principal:
    """Verified caller: immutable ``AuthContext`` plus directory attributes."""

    auth: AuthContext
    display_name: str
    roles: tuple[str, ...] = ()
    persona: str = "custom"
    title: str = ""

    @property
    def user_id(self) -> str:
        return self.auth.user_id

    @property
    def department(self) -> str | None:
        return self.auth.department

    @property
    def sso_token(self) -> str:
        return self.auth.sso_token

    def with_capabilities(self, capabilities: CapabilitySet) -> Principal:
        return Principal(
            auth=self.auth.with_capabilities(capabilities),
            display_name=self.display_name,
            roles=self.roles,
            persona=self.persona,
            title=self.title,
        )


@runtime_checkable
class TokenVerifier(Protocol):
    async def verify(self, token: str) -> Principal:
        """Return the verified principal or raise ``AuthenticationError``."""
        ...


@dataclass(frozen=True, slots=True)
class DemoIdentity:
    user_id: str
    display_name: str
    department: str
    roles: tuple[str, ...]
    persona: str
    title: str = ""


DEMO_IDENTITIES: Mapping[str, DemoIdentity] = {
    "token-alice": DemoIdentity(
        user_id="alice",
        display_name="Alice Chen",
        department="Platform Engineering",
        roles=("employee", "power_user", "finance_viewer", "hr_viewer", "ops_viewer"),
        persona="full_access",
        title="Full Access",
    ),
    "token-bob": DemoIdentity(
        user_id="bob",
        display_name="Bob Lin",
        department="Finance",
        roles=("employee", "finance_analyst"),
        persona="finance_only",
        title="Finance Only",
    ),
    "token-carol": DemoIdentity(
        user_id="carol",
        display_name="Carol Wu",
        department="New Hire Program",
        roles=("employee",),
        persona="restricted",
        title="Restricted",
    ),
}


@dataclass(slots=True)
class DemoTokenVerifier:
    """Mock SSO: fixed demo tokens + optional ``bearer:<user_id>`` load-test tokens."""

    identities: Mapping[str, DemoIdentity] = field(default_factory=lambda: dict(DEMO_IDENTITIES))
    allow_bearer_user_tokens: bool = True

    async def verify(self, token: str) -> Principal:
        if not isinstance(token, str) or not token or len(token) > MAX_TOKEN_CHARS:
            raise AuthenticationError("invalid bearer token")
        for known, ident in self.identities.items():
            if hmac.compare_digest(known.encode(), token.encode()):
                return self._principal(token, ident)
        if self.allow_bearer_user_tokens and token.startswith(BEARER_USER_PREFIX):
            user_id = validate_user_id(token[len(BEARER_USER_PREFIX) :])
            ident = DemoIdentity(
                user_id=user_id,
                display_name=user_id,
                department="",
                roles=("employee",),
                persona="custom",
                title="Custom",
            )
            return self._principal(token, ident)
        raise AuthenticationError("invalid bearer token")

    @staticmethod
    def _principal(token: str, ident: DemoIdentity) -> Principal:
        auth = AuthContext(
            user_id=ident.user_id,
            sso_token=token,
            department=ident.department or None,
            request_id=new_id(),
        )
        return Principal(
            auth=auth,
            display_name=ident.display_name,
            roles=ident.roles,
            persona=ident.persona,
            title=ident.title,
        )


def extract_token(request: Request, *, allow_query_token: bool) -> str:
    """Read ``Authorization: Bearer <token>`` (or ``?token=`` for browser EventSource)."""
    header = request.headers.get("authorization")
    if header:
        scheme, _, value = header.strip().partition(" ")
        if scheme.lower() != "bearer" or not value.strip():
            raise AuthenticationError("malformed Authorization header")
        return value.strip()
    if allow_query_token:
        token = request.query_params.get("token")
        if token:
            return token
    raise AuthenticationError("missing bearer token")


class Authenticator:
    """Verifies the token and attaches AAA capabilities (spec §9 defence lines 1-2)."""

    def __init__(self, verifier: TokenVerifier, permissions: PermissionPort | None = None) -> None:
        self._verifier = verifier
        self._permissions = permissions

    async def authenticate(self, request: Request, *, allow_query_token: bool = False) -> Principal:
        token = extract_token(request, allow_query_token=allow_query_token)
        principal = await self._verifier.verify(token)
        if not isinstance(principal, Principal):
            raise AuthenticationError("token verifier returned an invalid principal")
        if self._permissions is not None:
            try:
                caps = await self._permissions.resolve_capabilities(principal.auth)
            except HarnessError as exc:
                raise AuthenticationError("unable to resolve capabilities") from exc
            principal = principal.with_capabilities(caps)
        return principal
