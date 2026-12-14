"""``AAAClientAdapter``: least-privilege grants from the enterprise AAA service (spec §9, line 2).

* ``GET {grants_path}`` with ``Authorization: Bearer <sso_token>`` returns::

      {"user_id": "...", "domain_agents": [{"name", "description", "agent_card_url",
       "aaa_resource_id"}], "skills": [...], "mcp_tools": [...], "scopes": [...]}

* Results are cached for 60s under ``aaa:grants:{sha256(sso_token)}`` (spec §10.2);
  the raw token is never stored. Cached entries are bound to the user id they were
  issued for, and a response for a different subject is rejected.
* Concurrent misses for the same token share one AAA request (single-flight), which
  matters for the 1,000-concurrent-user load profile.
* AAA outages fail closed (:class:`AdapterUnavailableError`); ``is_allowed`` denies any
  unknown resource type.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Callable, Mapping
from typing import Any, Protocol

from agent_harness.adapters.outbound._common import (
    AdapterUnavailableError,
    require_auth,
    token_cache_key,
)
from agent_harness.domain.auth import AuthContext, CapabilitySet, DomainAgentInfo
from agent_harness.domain.errors import AuthenticationError

__all__ = [
    "AAAClientAdapter",
    "GrantCache",
    "InMemoryGrantCache",
    "RedisGrantCache",
    "capabilities_from_dict",
    "capabilities_to_dict",
    "capability_allows",
]

DEFAULT_TTL_SECONDS = 60.0

_RESOURCE_ALIASES = {
    "agent": "domain_agent",
    "domain_agent": "domain_agent",
    "skill": "skill",
    "tool": "mcp_tool",
    "mcp_tool": "mcp_tool",
    "scope": "scope",
}


def capability_allows(caps: CapabilitySet, resource_type: str, resource_id: str) -> bool:
    """Fail-closed permission check shared by real and mock AAA adapters."""
    kind = _RESOURCE_ALIASES.get(resource_type)
    if kind == "domain_agent":
        return caps.allows_agent(resource_id)
    if kind == "skill":
        return caps.allows_skill(resource_id)
    if kind == "mcp_tool":
        return caps.allows_tool(resource_id)
    if kind == "scope":
        return resource_id in caps.scopes
    return False


def capabilities_to_dict(caps: CapabilitySet) -> dict[str, Any]:
    return {
        "domain_agents": [
            {
                "name": a.name,
                "description": a.description,
                "agent_card_url": a.agent_card_url,
                "aaa_resource_id": a.aaa_resource_id,
            }
            for a in caps.domain_agents
        ],
        "skills": sorted(caps.skills),
        "mcp_tools": sorted(caps.mcp_tools),
        "scopes": sorted(caps.scopes),
    }


def capabilities_from_dict(data: Mapping[str, Any]) -> CapabilitySet:
    agents = []
    for item in data.get("domain_agents") or []:
        if isinstance(item, Mapping) and isinstance(item.get("name"), str):
            agents.append(
                DomainAgentInfo(
                    name=item["name"],
                    description=str(item.get("description") or ""),
                    agent_card_url=str(item.get("agent_card_url") or ""),
                    aaa_resource_id=item.get("aaa_resource_id"),
                )
            )

    def strings(key: str) -> frozenset[str]:
        return frozenset(str(v) for v in data.get(key) or [] if isinstance(v, str))

    return CapabilitySet(
        domain_agents=tuple(agents),
        skills=strings("skills"),
        mcp_tools=strings("mcp_tools"),
        scopes=strings("scopes"),
    )


# =============================================================================================
# Caches
# =============================================================================================


class GrantCache(Protocol):
    async def get(self, key: str) -> str | None: ...

    async def set(self, key: str, value: str, ttl_seconds: float) -> None: ...


class InMemoryGrantCache:
    def __init__(self, clock: Callable[[], float] = time.monotonic, max_entries: int = 50_000):
        self._clock = clock
        self._max = max_entries
        self._data: dict[str, tuple[float, str]] = {}

    async def get(self, key: str) -> str | None:
        item = self._data.get(key)
        if item is None:
            return None
        expires, value = item
        if expires <= self._clock():
            self._data.pop(key, None)
            return None
        return value

    async def set(self, key: str, value: str, ttl_seconds: float) -> None:
        if len(self._data) >= self._max:
            now = self._clock()
            self._data = {k: v for k, v in self._data.items() if v[0] > now}
            if len(self._data) >= self._max:
                self._data.pop(next(iter(self._data)))
        self._data[key] = (self._clock() + ttl_seconds, value)


class RedisGrantCache:
    """Shared cache across Main Agent pods (``aaa:grants:{sha256(token)}``, 60s TTL)."""

    def __init__(self, redis: Any) -> None:
        self._redis = redis

    async def get(self, key: str) -> str | None:
        value = await self._redis.get(key)
        if value is None:
            return None
        return value.decode("utf-8") if isinstance(value, bytes) else str(value)

    async def set(self, key: str, value: str, ttl_seconds: float) -> None:
        await self._redis.set(key, value, ex=max(1, int(ttl_seconds)))


# =============================================================================================
# Adapter
# =============================================================================================


class AAAClientAdapter:
    """``PermissionPort`` over the AAA HTTP API with a 60s token-hash cache."""

    def __init__(
        self,
        client: Any,
        *,
        grants_path: str = "/v1/grants",
        cache: GrantCache | None = None,
        ttl_seconds: float = DEFAULT_TTL_SECONDS,
        timeout_seconds: float = 5.0,
    ) -> None:
        self._client = client
        self._path = grants_path
        self._cache = cache or InMemoryGrantCache()
        self._ttl = ttl_seconds
        self._timeout = timeout_seconds
        self._inflight: dict[str, asyncio.Task[CapabilitySet]] = {}
        self.remote_calls = 0

    @staticmethod
    def cache_key(sso_token: str) -> str:
        return f"aaa:grants:{token_cache_key(sso_token)}"

    async def resolve_capabilities(self, auth: AuthContext) -> CapabilitySet:
        require_auth(auth)
        if not auth.sso_token:
            raise AuthenticationError("an SSO token is required to resolve AAA grants")
        key = self.cache_key(auth.sso_token)
        cached = await self._cache.get(key)
        if cached is not None:
            try:
                data = json.loads(cached)
                if data.get("user_id") == auth.user_id:
                    return capabilities_from_dict(data)
            except (ValueError, AttributeError):
                pass  # corrupt entry: refetch

        # Single-flight is keyed by token hash *and* user so a waiter can never receive
        # grants resolved for another identity.
        flight_key = f"{key}:{auth.user_id}"
        task = self._inflight.get(flight_key)
        if task is None:
            # the lookup runs as a detached producer task: every caller (leader included)
            # only *shields* it, so one cancelled caller (closed tab) never cancels the
            # shared lookup for the other concurrent callers waiting on the same token
            task = asyncio.get_running_loop().create_task(self._fetch_and_cache(auth, key))
            self._inflight[flight_key] = task
            task.add_done_callback(lambda t, k=flight_key: self._flight_done(k, t))
        return await asyncio.shield(task)

    def _flight_done(self, flight_key: str, task: asyncio.Task[CapabilitySet]) -> None:
        if self._inflight.get(flight_key) is task:
            del self._inflight[flight_key]
        if not task.cancelled():
            task.exception()  # mark retrieved: a failure nobody awaits must not warn

    async def _fetch_and_cache(self, auth: AuthContext, key: str) -> CapabilitySet:
        caps = await self._fetch(auth)
        await self._cache.set(
            key, json.dumps({"user_id": auth.user_id, **capabilities_to_dict(caps)}), self._ttl
        )
        return caps

    async def _fetch(self, auth: AuthContext) -> CapabilitySet:
        import httpx

        self.remote_calls += 1
        try:
            response = await self._client.get(
                self._path,
                headers={"Authorization": f"Bearer {auth.sso_token}"},
                timeout=self._timeout,
            )
        except httpx.HTTPError as exc:
            raise AdapterUnavailableError(f"AAA unreachable: {exc!r}") from exc
        if response.status_code in (401, 403):
            raise AuthenticationError("AAA rejected the SSO token")
        if response.status_code >= 400:
            raise AdapterUnavailableError(f"AAA error HTTP {response.status_code}")
        try:
            data = response.json()
        except ValueError as exc:
            raise AdapterUnavailableError("AAA returned invalid JSON") from exc
        subject = data.get("user_id")
        if subject is not None and subject != auth.user_id:
            raise AuthenticationError("AAA grants were issued for a different user")
        return capabilities_from_dict(data)

    async def is_allowed(self, auth: AuthContext, resource_type: str, resource_id: str) -> bool:
        caps = await self.resolve_capabilities(auth)
        return capability_allows(caps, resource_type, resource_id)
