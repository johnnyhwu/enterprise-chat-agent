"""Small helpers shared by outbound adapters (never imported by domain/ports/application)."""

from __future__ import annotations

import hashlib
import json
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from typing import Any, Protocol

from agent_harness.domain.auth import AuthContext
from agent_harness.domain.common import is_uuid
from agent_harness.domain.errors import HarnessError, NotFoundError, ValidationError

# Same statement as pg_session_tree: `SET LOCAL app.current_user_id = $1`, parameterised.
SET_LOCAL_TENANT_SQL = "SELECT set_config('app.current_user_id', $1, true)"


class AdapterUnavailableError(HarnessError):
    """An infrastructure dependency (MinIO, Redis, AAA, sandbox, ...) is unavailable."""


class PermissionDeniedError(HarnessError):
    """The caller's AAA grants do not allow this action."""


def require_auth(auth: AuthContext) -> AuthContext:
    if not isinstance(auth, AuthContext):
        raise ValidationError("a verified AuthContext is required")
    return auth


def require_uuid(value: object, error: type[Exception] = NotFoundError) -> str:
    """Malformed ids can never match a row: fail before touching storage."""
    if not is_uuid(value):
        raise error(str(value))
    return str(value)


def token_cache_key(sso_token: str) -> str:
    """Cache key derived from the SSO token; the raw token is never stored."""
    return hashlib.sha256(sso_token.encode("utf-8")).hexdigest()


def estimate_tokens_for_text(text: str) -> int:
    """Cheap, deterministic token estimate (~4 chars/token, CJK ~1 char/token)."""
    if not text:
        return 0
    cjk = sum(1 for ch in text if "　" <= ch <= "鿿" or "가" <= ch <= "힯")
    return cjk + max(1, (len(text) - cjk + 3) // 4)


def dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)


class PgConnection(Protocol):
    """The subset of ``asyncpg.Connection`` used by adapters (eases faking in tests)."""

    async def execute(self, query: str, *args: Any) -> str: ...

    async def fetch(self, query: str, *args: Any) -> list[Mapping[str, Any]]: ...

    async def fetchrow(self, query: str, *args: Any) -> Mapping[str, Any] | None: ...

    async def fetchval(self, query: str, *args: Any) -> Any: ...


@asynccontextmanager
async def tenant_transaction(pool: Any, auth: AuthContext) -> AsyncIterator[Any]:
    """Acquire a pooled connection, open a transaction and scope RLS to the caller.

    ``set_config(..., true)`` is transaction-local, so a pooled connection never
    leaks a tenant to the next borrower.
    """
    require_auth(auth)
    async with pool.acquire() as conn, conn.transaction():
        await conn.execute(SET_LOCAL_TENANT_SQL, auth.user_id)
        yield conn
