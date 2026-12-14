"""``LayeredSkillRegistryAdapter`` (spec §7.2).

Resolution for one caller:

1. load candidates: every ``official`` and ``department`` skill + the caller's own
   ``user`` skills (never another user's);
2. keep the highest semantic version per ``(scope, name)``;
3. AAA filter: shared (official/department) skills must be granted in
   ``auth.capabilities.skills`` by name or ``aaa_resource_id``; user skills are always
   visible to their owner *unless* they fork a base skill the caller is not granted;
4. overlay ``user > department > official`` by name (domain ``resolve_layered_skills``).

``list_effective_skills`` omits bodies (progressive disclosure); ``load_skill`` returns
the full body. ``save_user_skill`` always stamps ``owner_id = auth.user_id``.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import re
from collections.abc import Iterable, Mapping
from typing import Any, Protocol

from agent_harness.adapters.outbound._common import require_auth, tenant_transaction
from agent_harness.domain.auth import AuthContext
from agent_harness.domain.common import new_id
from agent_harness.domain.errors import SkillNotFoundError, ValidationError
from agent_harness.domain.skill import SkillDefinition, SkillScope, resolve_layered_skills

__all__ = [
    "InMemorySkillSource",
    "LayeredSkillRegistryAdapter",
    "OutdatedFork",
    "PgSkillSource",
    "SkillSource",
    "version_key",
]

MAX_SKILL_BODY_CHARS = 256 * 1024
_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_\-]{0,127}$")


def version_key(version: str) -> tuple[Any, ...]:
    """Sort key for semantic-ish versions (``1.10.0`` > ``1.9.3``; numeric parts first)."""
    parts = re.split(r"[.\-+]", version.strip().lstrip("vV"))
    return tuple((0, int(p), "") if p.isdigit() else (1, 0, p) for p in parts)


class SkillSource(Protocol):
    async def fetch_candidates(self, auth: AuthContext) -> list[SkillDefinition]:
        """Shared (official/department) skills + the caller's own user skills only."""
        ...

    async def insert_user_skill(self, auth: AuthContext, skill: SkillDefinition) -> None: ...


class InMemorySkillSource:
    def __init__(self, skills: Iterable[SkillDefinition] = ()) -> None:
        self._skills: list[SkillDefinition] = []
        for skill in skills:
            self.publish(skill)
        self._lock = asyncio.Lock()

    def publish(self, skill: SkillDefinition) -> None:
        """Platform/admin path (bypasses tenant rules, like the BYPASSRLS migration role)."""
        self._skills.append(skill)

    async def fetch_candidates(self, auth: AuthContext) -> list[SkillDefinition]:
        require_auth(auth)
        return [
            s for s in self._skills if s.scope is not SkillScope.USER or s.owner_id == auth.user_id
        ]

    async def insert_user_skill(self, auth: AuthContext, skill: SkillDefinition) -> None:
        require_auth(auth)
        if skill.scope is not SkillScope.USER or skill.owner_id != auth.user_id:
            raise ValidationError("tenants may only write their own user-scope skills")
        async with self._lock:
            if any(
                s.scope is SkillScope.USER
                and s.owner_id == auth.user_id
                and s.name == skill.name
                and s.version == skill.version
                for s in self._skills
            ):
                raise ValidationError(f"user skill {skill.name}@{skill.version} already exists")
            self._skills.append(skill)


def _row_skill(row: Mapping[str, Any]) -> SkillDefinition:
    refs = row.get("script_refs") or []
    if isinstance(refs, str):
        refs = json.loads(refs)

    def s(v: Any) -> str | None:
        return None if v is None else str(v)

    return SkillDefinition(
        id=str(row["id"]),
        name=row["name"],
        scope=SkillScope(row["scope"]),
        version=row["version"],
        description=row["description"],
        markdown_body=row.get("markdown_body") or "",
        owner_id=row.get("owner_id"),
        aaa_resource_id=row.get("aaa_resource_id"),
        base_skill_id=s(row.get("base_skill_id")),
        base_version=row.get("base_version"),
        script_refs=tuple(refs),
    )


class PgSkillSource:
    """``skills`` table; RLS (``skills_read``) also hides other users' rows."""

    _COLS = (
        "id, name, scope, owner_id, aaa_resource_id, version, base_skill_id, base_version, "
        "description, markdown_body, script_refs"
    )

    def __init__(self, pool: Any) -> None:
        self._pool = pool

    async def fetch_candidates(self, auth: AuthContext) -> list[SkillDefinition]:
        async with tenant_transaction(self._pool, auth) as conn:
            rows = await conn.fetch(
                f"SELECT {self._COLS} FROM skills "
                "WHERE scope <> 'user' OR (scope = 'user' AND owner_id = $1)",
                auth.user_id,
            )
        return [_row_skill(r) for r in rows]

    async def insert_user_skill(self, auth: AuthContext, skill: SkillDefinition) -> None:
        if skill.scope is not SkillScope.USER or skill.owner_id != auth.user_id:
            raise ValidationError("tenants may only write their own user-scope skills")
        async with tenant_transaction(self._pool, auth) as conn:
            await conn.execute(
                "INSERT INTO skills (id, name, scope, owner_id, aaa_resource_id, version, "
                "base_skill_id, base_version, description, markdown_body, script_refs) "
                "VALUES ($1, $2, 'user', $3, NULL, $4, $5, $6, $7, $8, $9::jsonb)",
                skill.id,
                skill.name,
                auth.user_id,
                skill.version,
                skill.base_skill_id,
                skill.base_version,
                skill.description,
                skill.markdown_body,
                json.dumps(list(skill.script_refs)),
            )


@dataclasses.dataclass(frozen=True, slots=True)
class OutdatedFork:
    user_skill: SkillDefinition
    base_version: str | None
    latest_version: str


class LayeredSkillRegistryAdapter:
    """``SkillRegistryPort`` over a :class:`SkillSource`."""

    def __init__(self, source: SkillSource | None = None) -> None:
        self._source = source or InMemorySkillSource()

    # -- resolution ----------------------------------------------------------------------

    @staticmethod
    def _granted(auth: AuthContext, skill: SkillDefinition) -> bool:
        caps = auth.capabilities
        return caps.allows_skill(skill.name) or (
            skill.aaa_resource_id is not None and caps.allows_skill(skill.aaa_resource_id)
        )

    @staticmethod
    def _latest(skills: Iterable[SkillDefinition]) -> list[SkillDefinition]:
        best: dict[tuple[SkillScope, str], SkillDefinition] = {}
        for skill in skills:
            key = (skill.scope, skill.name)
            current = best.get(key)
            if current is None or version_key(skill.version) > version_key(current.version):
                best[key] = skill
        return list(best.values())

    async def _resolve(self, auth: AuthContext) -> dict[str, SkillDefinition]:
        require_auth(auth)
        candidates = await self._source.fetch_candidates(auth)
        candidates = [
            s for s in candidates if s.scope is not SkillScope.USER or s.owner_id == auth.user_id
        ]
        shared_by_id = {s.id: s for s in candidates if s.scope is not SkillScope.USER}
        allowed: list[SkillDefinition] = []
        for skill in self._latest(candidates):
            if skill.scope is SkillScope.USER:
                base = shared_by_id.get(skill.base_skill_id or "")
                if skill.base_skill_id is not None and (
                    base is None or not self._granted(auth, base)
                ):
                    continue  # fork of a skill this caller may not use
                allowed.append(skill)
            elif self._granted(auth, skill):
                allowed.append(skill)
        return resolve_layered_skills(allowed)

    # -- SkillRegistryPort ---------------------------------------------------------------

    async def list_effective_skills(self, auth: AuthContext) -> list[SkillDefinition]:
        effective = await self._resolve(auth)
        return [
            dataclasses.replace(skill, markdown_body="") for _, skill in sorted(effective.items())
        ]

    async def load_skill(self, auth: AuthContext, name: str) -> SkillDefinition:
        effective = await self._resolve(auth)
        skill = effective.get(name)
        if skill is None:
            raise SkillNotFoundError(name)
        return skill

    async def save_user_skill(self, auth: AuthContext, skill: SkillDefinition) -> SkillDefinition:
        require_auth(auth)
        if skill.scope is not SkillScope.USER:
            raise ValidationError("only user-scope skills can be saved by tenants")
        if skill.owner_id != auth.user_id:
            raise ValidationError("owner_id must be the calling user")
        if not _NAME_RE.fullmatch(skill.name):
            raise ValidationError(f"invalid skill name: {skill.name!r}")
        if len(skill.markdown_body) > MAX_SKILL_BODY_CHARS:
            raise ValidationError("skill body too large")
        base_version = skill.base_version
        if skill.base_skill_id is not None:
            candidates = await self._source.fetch_candidates(auth)
            base = next(
                (
                    s
                    for s in candidates
                    if s.id == skill.base_skill_id and s.scope is not SkillScope.USER
                ),
                None,
            )
            if base is None or not self._granted(auth, base):
                raise SkillNotFoundError(skill.base_skill_id)
            base_version = base_version or base.version
        stored = dataclasses.replace(
            skill,
            id=skill.id or new_id(),
            owner_id=auth.user_id,
            aaa_resource_id=None,
            base_version=base_version,
        )
        await self._source.insert_user_skill(auth, stored)
        return stored

    async def find_outdated_forks(self, auth: AuthContext) -> list[OutdatedFork]:
        """User forks whose official/department base has a newer version (UI hint)."""
        require_auth(auth)
        candidates = await self._source.fetch_candidates(auth)
        by_id = {s.id: s for s in candidates}
        latest = {(s.scope, s.name): s for s in self._latest(candidates)}
        result: list[OutdatedFork] = []
        for skill in candidates:
            if skill.scope is not SkillScope.USER or skill.owner_id != auth.user_id:
                continue
            base = by_id.get(skill.base_skill_id or "")
            if base is None:
                continue
            newest = latest[(base.scope, base.name)]
            reference = skill.base_version or base.version
            if version_key(newest.version) > version_key(reference):
                result.append(OutdatedFork(skill, skill.base_version, newest.version))
        return result
