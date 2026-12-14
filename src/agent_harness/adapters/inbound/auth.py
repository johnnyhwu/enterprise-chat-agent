"""Inbound authentication: SSO bearer token -> verified, AAA-resolved ``AuthContext``.

This is the *only* place where an ``AuthContext`` is minted for HTTP / A2A traffic
(spec §9, defence line 1): ``user_id`` comes exclusively from a verified token, never
from a request body or LLM tool arguments. Capabilities are then resolved through
``PermissionPort`` (defence line 2), so everything downstream sees least-privilege grants.

Verifiers:

* :class:`HS256JWTVerifier` — stdlib-only OIDC/JWT (HS256) verification with
  ``exp`` / ``nbf`` / ``iss`` / ``aud`` checks (production when the IdP shares a secret,
  or behind a gateway that re-signs tokens).
* :class:`MockSSOTokenVerifier` — Phase 1 dev/load-test tokens ``mock-sso:<user_id>[:<dept>]``.
* :class:`StaticTokenVerifier` — fixed token -> user map (service accounts, tests).
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import math
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

from agent_harness.domain.auth import AuthContext, validate_user_id
from agent_harness.domain.errors import AuthenticationError
from agent_harness.ports.governance import PermissionPort

__all__ = [
    "MAX_TOKEN_CHARS",
    "MOCK_TOKEN_PREFIX",
    "Authenticator",
    "HS256JWTVerifier",
    "MockSSOTokenVerifier",
    "StaticTokenVerifier",
    "TokenVerifier",
    "VerifiedIdentity",
    "mint_hs256_jwt",
    "mock_token",
    "parse_bearer",
]

MAX_TOKEN_CHARS = 8_192
MOCK_TOKEN_PREFIX = "mock-sso:"


@dataclass(frozen=True, slots=True)
class VerifiedIdentity:
    user_id: str
    department: str | None = None


@runtime_checkable
class TokenVerifier(Protocol):
    async def verify(self, token: str) -> VerifiedIdentity:
        """Return the identity proven by ``token`` or raise ``AuthenticationError``."""
        ...


def parse_bearer(authorization: str | None) -> str:
    if not authorization or not isinstance(authorization, str):
        raise AuthenticationError("missing Authorization header")
    scheme, _, token = authorization.strip().partition(" ")
    token = token.strip()
    if scheme.lower() != "bearer" or not token:
        raise AuthenticationError("Authorization must use the Bearer scheme")
    if len(token) > MAX_TOKEN_CHARS or any(ch.isspace() for ch in token):
        raise AuthenticationError("malformed bearer token")
    return token


# --------------------------------------------------------------------------- verifiers


def mock_token(user_id: str, department: str | None = None) -> str:
    """Build a Phase 1 mock SSO token (never accepted by the JWT verifier)."""
    validate_user_id(user_id)
    return f"{MOCK_TOKEN_PREFIX}{user_id}" + (f":{department}" if department else "")


class MockSSOTokenVerifier:
    """Accepts Phase 1 dev/load-test tokens: ``mock-sso:<user_id>[:<dept>]``, ``token-<user_id>``, or ``bearer:<user_id>``."""

    async def verify(self, token: str) -> VerifiedIdentity:
        if not isinstance(token, str):
            raise AuthenticationError("invalid SSO token")
        department: str | None = None
        if token.startswith(MOCK_TOKEN_PREFIX):
            body = token[len(MOCK_TOKEN_PREFIX) :]
            user_id, _, dept = body.partition(":")
            department = dept or None
        elif token.startswith("bearer:"):
            user_id = token[len("bearer:") :]
        elif token.startswith("token-"):
            user_id = token[len("token-") :]
        else:
            raise AuthenticationError("invalid SSO token")
        try:
            validate_user_id(user_id)
        except AuthenticationError as exc:
            raise AuthenticationError("invalid SSO token") from exc
        return VerifiedIdentity(user_id=user_id, department=department)


class StaticTokenVerifier:
    def __init__(self, tokens: Mapping[str, str | VerifiedIdentity]) -> None:
        self._tokens: dict[str, VerifiedIdentity] = {}
        for token, ident in tokens.items():
            if isinstance(ident, str):
                ident = VerifiedIdentity(validate_user_id(ident))
            self._tokens[token] = ident

    async def verify(self, token: str) -> VerifiedIdentity:
        for known, ident in self._tokens.items():
            if hmac.compare_digest(known.encode(), token.encode()):
                return ident
        raise AuthenticationError("invalid SSO token")


def _b64url_decode(segment: str) -> bytes:
    padded = segment + "=" * (-len(segment) % 4)
    try:
        return base64.urlsafe_b64decode(padded.encode("ascii"))
    except (binascii.Error, ValueError, UnicodeEncodeError) as exc:
        raise AuthenticationError("malformed token encoding") from exc


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def mint_hs256_jwt(claims: Mapping[str, Any], secret: str) -> str:
    """Sign ``claims`` as an HS256 JWT (tests, local tooling, service-to-service)."""
    header = _b64url_encode(json.dumps({"alg": "HS256", "typ": "JWT"}).encode())
    payload = _b64url_encode(json.dumps(dict(claims), separators=(",", ":")).encode())
    signing_input = f"{header}.{payload}".encode("ascii")
    sig = hmac.new(secret.encode(), signing_input, hashlib.sha256).digest()
    return f"{header}.{payload}.{_b64url_encode(sig)}"


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f"invalid JSON constant: {token}")


class HS256JWTVerifier:
    """Verify HS256-signed JWTs with registered-claim checks (stdlib only)."""

    def __init__(
        self,
        secret: str,
        *,
        issuer: str | None = None,
        audience: str | None = None,
        user_claims: Sequence[str] = ("preferred_username", "sub"),
        department_claim: str = "department",
        leeway_seconds: int = 30,
        require_exp: bool = True,
        clock: Callable[[], float] = time.time,
    ) -> None:
        if not secret or len(secret) < 16:
            raise ValueError("JWT secret must be at least 16 characters")
        self._secret = secret.encode()
        self._issuer = issuer
        self._audience = audience
        self._user_claims = tuple(user_claims)
        self._dept_claim = department_claim
        self._leeway = leeway_seconds
        self._require_exp = require_exp
        self._clock = clock

    async def verify(self, token: str) -> VerifiedIdentity:
        parts = token.split(".")
        if len(parts) != 3:
            raise AuthenticationError("malformed JWT")
        try:
            header = json.loads(_b64url_decode(parts[0]), parse_constant=_reject_json_constant)
            claims = json.loads(_b64url_decode(parts[1]), parse_constant=_reject_json_constant)
        except ValueError as exc:
            raise AuthenticationError("malformed JWT") from exc
        if not isinstance(header, dict) or header.get("alg") != "HS256":
            raise AuthenticationError("unsupported JWT algorithm")  # blocks alg=none
        expected = hmac.new(
            self._secret, f"{parts[0]}.{parts[1]}".encode("ascii"), hashlib.sha256
        ).digest()
        if not hmac.compare_digest(expected, _b64url_decode(parts[2])):
            raise AuthenticationError("invalid JWT signature")
        if not isinstance(claims, dict):
            raise AuthenticationError("malformed JWT claims")
        self._check_times(claims)
        if self._issuer is not None and claims.get("iss") != self._issuer:
            raise AuthenticationError("unexpected token issuer")
        if self._audience is not None:
            aud = claims.get("aud")
            auds = aud if isinstance(aud, list) else [aud]
            if self._audience not in auds:
                raise AuthenticationError("token audience mismatch")
        user_id = next(
            (claims[c] for c in self._user_claims if isinstance(claims.get(c), str) and claims[c]),
            None,
        )
        if user_id is None:
            raise AuthenticationError("token carries no user identity")
        validate_user_id(user_id)
        dept = claims.get(self._dept_claim)
        return VerifiedIdentity(user_id, dept if isinstance(dept, str) and dept else None)

    def _check_times(self, claims: Mapping[str, Any]) -> None:
        now = self._clock()
        exp = claims.get("exp")
        if exp is None:
            if self._require_exp:
                raise AuthenticationError("token has no expiry")
        elif (
            isinstance(exp, bool)
            or not isinstance(exp, int | float)
            or not math.isfinite(exp)
            or now > exp + self._leeway
        ):
            raise AuthenticationError("token expired")
        nbf = claims.get("nbf")
        if nbf is not None and (
            isinstance(nbf, bool)
            or not isinstance(nbf, int | float)
            or not math.isfinite(nbf)
            or now + self._leeway < nbf
        ):
            raise AuthenticationError("token not yet valid")


# --------------------------------------------------------------------------- authenticator


class Authenticator:
    """``Authorization`` header -> verified ``AuthContext`` with AAA capabilities."""

    def __init__(self, verifier: TokenVerifier, permissions: PermissionPort | None = None) -> None:
        self._verifier = verifier
        self._permissions = permissions

    @property
    def permissions(self) -> PermissionPort | None:
        return self._permissions

    async def authenticate(
        self, authorization: str | None, *, request_id: str | None = None
    ) -> AuthContext:
        token = parse_bearer(authorization)
        identity = await self._verifier.verify(token)
        auth = AuthContext(
            user_id=identity.user_id,
            sso_token=token,
            department=identity.department,
            request_id=request_id,
        )
        if self._permissions is not None:
            auth = auth.with_capabilities(await self._permissions.resolve_capabilities(auth))
        return auth
