"""``StructuredMemoryAdapter``: Phase 2 unified long-term memory (spec §21.4).

Implements the exact same ``MemoryPort`` protocol as ``FullSnapshotMemoryAdapter`` and
shares the ``user_memories`` PostgreSQL table (RLS enforced) with three additive columns:
``memory_type``, ``topic_key``, and ``superseded_by_id``.

Key capabilities:
* **Layered prefix loading (KV-Cache safe)**:
  - ``instruction`` & recent 5 ``notification_log`` entries render in full inside the
    frozen system-prompt snapshot.
  - ``note`` & ``task_progress`` entries render as compact one-line index entries
    (``topic_key: preview``); the model calls ``read_memory(topic_key)`` on demand.
* **Supersession chains (Cloudflare-style)**:
  Updating an existing ``topic_key`` marks the prior active row with
  ``superseded_by_id = new_id`` instead of hard-deleting it, preserving an audit trail
  while ensuring active recall never surfaces conflicting old facts.
* **Offline Dreaming**: ``consolidate_async`` supports a pluggable LLM consolidator and
  deduplicates/trims active entries safely.
* **Security**: reuses ``scan_memory_content`` on every write AND load.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import replace
from typing import Any, Protocol

from agent_harness.adapters.outbound._common import require_auth, tenant_transaction
from agent_harness.adapters.outbound.memory_snapshot import (
    BLOCKED_ENTRY,
    MAX_ENTRY_CHARS,
    sanitize_memory_text,
    scan_memory_content,
    strip_think_blocks,
)
from agent_harness.domain.auth import AuthContext
from agent_harness.domain.common import new_id, utcnow
from agent_harness.domain.errors import ValidationError
from agent_harness.domain.runtime import MemoryType, StructuredMemoryEntry
from agent_harness.domain.skill import ToolDefinition

__all__ = [
    "READ_MEMORY_TOOL",
    "STRUCTURED_UPDATE_MEMORY_TOOL",
    "InMemoryStructuredMemoryBackend",
    "PgStructuredMemoryBackend",
    "StructuredMemoryAdapter",
    "StructuredMemoryBackend",
]

_TOPIC_KEY_RE = re.compile(r"^[a-z0-9][a-z0-9._\-]{0,127}$")
RECENT_NOTIFICATIONS_LIMIT = 5
INDEX_PREVIEW_CHARS = 72


def _norm_topic_key(raw: str | None) -> str | None:
    if raw is None:
        return None
    key = raw.strip().lower().replace(" ", "_")
    if not key:
        return None
    if not _TOPIC_KEY_RE.fullmatch(key):
        raise ValidationError(f"invalid topic_key: {raw!r}")
    return key


class StructuredMemoryBackend(Protocol):
    async def list_active(self, auth: AuthContext) -> list[StructuredMemoryEntry]: ...

    async def list_all(self, auth: AuthContext) -> list[StructuredMemoryEntry]: ...

    async def get_active_by_topic(
        self, auth: AuthContext, topic_key: str
    ) -> StructuredMemoryEntry | None: ...

    async def add_with_supersession(
        self,
        auth: AuthContext,
        *,
        memory_type: MemoryType,
        category: str,
        content: str,
        topic_key: str | None = None,
    ) -> tuple[StructuredMemoryEntry, str | None]:
        """Insert a new active entry; if ``topic_key`` already has an active entry, mark
        the older row ``superseded_by_id = new.id`` and return ``(new_entry, old_id)``."""
        ...

    async def supersede(self, auth: AuthContext, entry_id: str, by_id: str | None) -> None: ...

    async def delete(self, auth: AuthContext, entry_ids: Sequence[str]) -> int: ...


class InMemoryStructuredMemoryBackend:
    def __init__(self) -> None:
        self._entries: dict[str, StructuredMemoryEntry] = {}
        self._lock = asyncio.Lock()

    async def list_active(self, auth: AuthContext) -> list[StructuredMemoryEntry]:
        require_auth(auth)
        rows = [
            e
            for e in self._entries.values()
            if e.user_id == auth.user_id and e.superseded_by_id is None
        ]
        rows.sort(key=lambda e: (e.memory_type.value, e.topic_key or "", e.updated_at, e.id))
        return rows

    async def list_all(self, auth: AuthContext) -> list[StructuredMemoryEntry]:
        require_auth(auth)
        rows = [e for e in self._entries.values() if e.user_id == auth.user_id]
        rows.sort(key=lambda e: (e.updated_at, e.id))
        return rows

    async def get_active_by_topic(
        self, auth: AuthContext, topic_key: str
    ) -> StructuredMemoryEntry | None:
        require_auth(auth)
        for e in self._entries.values():
            if (
                e.user_id == auth.user_id
                and e.superseded_by_id is None
                and e.topic_key == topic_key
            ):
                return e
        return None

    async def add_with_supersession(
        self,
        auth: AuthContext,
        *,
        memory_type: MemoryType,
        category: str,
        content: str,
        topic_key: str | None = None,
    ) -> tuple[StructuredMemoryEntry, str | None]:
        require_auth(auth)
        entry = StructuredMemoryEntry(
            id=new_id(),
            user_id=auth.user_id,
            memory_type=memory_type,
            category=category,
            content=content,
            updated_at=utcnow(),
            topic_key=topic_key,
            superseded_by_id=None,
        )
        superseded_id: str | None = None
        async with self._lock:
            if topic_key is not None:
                for eid, existing in list(self._entries.items()):
                    if (
                        existing.user_id == auth.user_id
                        and existing.superseded_by_id is None
                        and existing.topic_key == topic_key
                    ):
                        self._entries[eid] = replace(existing, superseded_by_id=entry.id)
                        superseded_id = eid
            self._entries[entry.id] = entry
        return entry, superseded_id

    async def supersede(self, auth: AuthContext, entry_id: str, by_id: str | None) -> None:
        require_auth(auth)
        async with self._lock:
            existing = self._entries.get(entry_id)
            if existing is not None and existing.user_id == auth.user_id:
                self._entries[entry_id] = replace(existing, superseded_by_id=by_id or entry_id)

    async def delete(self, auth: AuthContext, entry_ids: Sequence[str]) -> int:
        require_auth(auth)
        removed = 0
        async with self._lock:
            for eid in entry_ids:
                e = self._entries.get(eid)
                if e is not None and e.user_id == auth.user_id:
                    del self._entries[eid]
                    removed += 1
        return removed


def _row_to_entry(row: Mapping[str, Any]) -> StructuredMemoryEntry:
    return StructuredMemoryEntry(
        id=str(row["id"]),
        user_id=row["user_id"],
        memory_type=MemoryType(row["memory_type"]),
        category=row["category"],
        content=row["content"],
        updated_at=row["updated_at"],
        topic_key=row["topic_key"],
        superseded_by_id=str(row["superseded_by_id"]) if row["superseded_by_id"] else None,
    )


class PgStructuredMemoryBackend:
    """PostgreSQL RLS backend on unified ``user_memories`` table."""

    def __init__(self, pool: Any) -> None:
        self._pool = pool

    async def list_active(self, auth: AuthContext) -> list[StructuredMemoryEntry]:
        async with tenant_transaction(self._pool, auth) as conn:
            rows = await conn.fetch(
                """
                SELECT id, user_id, memory_type, category, content, updated_at,
                       topic_key, superseded_by_id
                FROM user_memories
                WHERE user_id = $1 AND superseded_by_id IS NULL
                ORDER BY memory_type ASC, topic_key ASC NULLS LAST, updated_at ASC, id ASC
                """,
                auth.user_id,
            )
        return [_row_to_entry(r) for r in rows]

    async def list_all(self, auth: AuthContext) -> list[StructuredMemoryEntry]:
        async with tenant_transaction(self._pool, auth) as conn:
            rows = await conn.fetch(
                """
                SELECT id, user_id, memory_type, category, content, updated_at,
                       topic_key, superseded_by_id
                FROM user_memories
                WHERE user_id = $1
                ORDER BY updated_at ASC, id ASC
                """,
                auth.user_id,
            )
        return [_row_to_entry(r) for r in rows]

    async def get_active_by_topic(
        self, auth: AuthContext, topic_key: str
    ) -> StructuredMemoryEntry | None:
        async with tenant_transaction(self._pool, auth) as conn:
            row = await conn.fetchrow(
                """
                SELECT id, user_id, memory_type, category, content, updated_at,
                       topic_key, superseded_by_id
                FROM user_memories
                WHERE user_id = $1 AND topic_key = $2 AND superseded_by_id IS NULL
                ORDER BY updated_at DESC
                LIMIT 1
                """,
                auth.user_id,
                topic_key,
            )
        return _row_to_entry(row) if row is not None else None

    async def add_with_supersession(
        self,
        auth: AuthContext,
        *,
        memory_type: MemoryType,
        category: str,
        content: str,
        topic_key: str | None = None,
    ) -> tuple[StructuredMemoryEntry, str | None]:
        entry_id = new_id()
        superseded_id: str | None = None
        async with tenant_transaction(self._pool, auth) as conn:
            if topic_key is not None:
                # serialise writers of the same (user, topic): without it two concurrent
                # READ COMMITTED inserts each miss the other's new row and BOTH stay active
                await conn.execute(
                    "SELECT pg_advisory_xact_lock(hashtext($1))",
                    f"{auth.user_id}:mem:{topic_key}",
                )
            row = await conn.fetchrow(
                """
                INSERT INTO user_memories
                    (id, user_id, memory_type, category, content, topic_key)
                VALUES ($1, $2, $3, $4, $5, $6)
                RETURNING id, user_id, memory_type, category, content, updated_at,
                          topic_key, superseded_by_id
                """,
                entry_id,
                auth.user_id,
                memory_type.value,
                category,
                content,
                topic_key,
            )
            if topic_key is not None:
                prev = await conn.fetchrow(
                    """
                    UPDATE user_memories
                    SET superseded_by_id = $1
                    WHERE user_id = $2 AND topic_key = $3
                      AND id <> $1 AND superseded_by_id IS NULL
                    RETURNING id
                    """,
                    entry_id,
                    auth.user_id,
                    topic_key,
                )
                if prev is not None:
                    superseded_id = str(prev["id"])
        return _row_to_entry(row), superseded_id

    async def supersede(self, auth: AuthContext, entry_id: str, by_id: str | None) -> None:
        async with tenant_transaction(self._pool, auth) as conn:
            await conn.execute(
                """
                UPDATE user_memories SET superseded_by_id = $3
                WHERE user_id = $1 AND id = $2::uuid
                """,
                auth.user_id,
                entry_id,
                by_id or entry_id,
            )

    async def delete(self, auth: AuthContext, entry_ids: Sequence[str]) -> int:
        if not entry_ids:
            return 0
        async with tenant_transaction(self._pool, auth) as conn:
            status = await conn.execute(
                "DELETE FROM user_memories WHERE user_id = $1 AND id = ANY($2::uuid[])",
                auth.user_id,
                list(entry_ids),
            )
        try:
            return int(str(status).rsplit(" ", 1)[-1])
        except ValueError:
            return 0


STRUCTURED_UPDATE_MEMORY_TOOL = ToolDefinition(
    name="update_memory",
    description=(
        "Persist or update a structured long-term memory for the current user. "
        "Provide topic_key to supersede an earlier fact on the same topic without losing audit history."
    ),
    parameters_schema={
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": ["add", "replace", "remove"]},
            "content": {"type": "string", "description": "Memory text (max 1000 chars)."},
            "memory_type": {
                "type": "string",
                "enum": ["instruction", "note", "task_progress", "notification_log"],
                "description": "Memory layer: instruction (always loaded), note/task_progress (index-first), notification_log.",
            },
            "topic_key": {
                "type": "string",
                "description": "Stable topic key (e.g. 'pref.chart_style') enabling supersession chains.",
            },
            "category": {"type": "string", "description": "Optional subcategory tag."},
        },
        "required": ["action", "content"],
        "additionalProperties": False,
    },
)

READ_MEMORY_TOOL = ToolDefinition(
    name="read_memory",
    description="Read the full content of an indexed user memory by its topic_key.",
    parameters_schema={
        "type": "object",
        "properties": {
            "topic_key": {
                "type": "string",
                "description": "Topic key shown in <user-memory> index.",
            }
        },
        "required": ["topic_key"],
        "additionalProperties": False,
    },
)

StructuredConsolidator = Callable[
    [AuthContext, list[StructuredMemoryEntry]], Awaitable[list[StructuredMemoryEntry]]
]


class StructuredMemoryAdapter:
    """Phase 2 ``MemoryPort``: layered prefix snapshot + supersession chains + Dreaming."""

    def __init__(
        self,
        backend: StructuredMemoryBackend | None = None,
        *,
        max_snapshot_chars: int = 4_000,
        recent_notifications: int = RECENT_NOTIFICATIONS_LIMIT,
        consolidator: StructuredConsolidator | None = None,
    ) -> None:
        self._backend = backend or InMemoryStructuredMemoryBackend()
        self._max_chars = max_snapshot_chars
        self._recent_notifications = recent_notifications
        self._consolidator = consolidator

    async def load_session_snapshot(self, auth: AuthContext) -> str:
        require_auth(auth)
        active = await self._backend.list_active(auth)
        if not active:
            return ""

        instructions = [e for e in active if e.memory_type is MemoryType.INSTRUCTION]
        notifications = sorted(
            [e for e in active if e.memory_type is MemoryType.NOTIFICATION_LOG],
            key=lambda e: (e.updated_at, e.id),
            reverse=True,
        )[: self._recent_notifications]
        notes = [e for e in active if e.memory_type is MemoryType.NOTE]
        tasks = [e for e in active if e.memory_type is MemoryType.TASK_PROGRESS]

        lines = ["<user-memory>"]
        used = len(lines[0]) + len("</user-memory>")

        def _append_line(line: str) -> bool:
            nonlocal used
            if used + len(line) + 1 > self._max_chars:
                return False
            lines.append(line)
            used += len(line) + 1
            return True

        def _safe(text: str) -> str:
            return BLOCKED_ENTRY if scan_memory_content(text) is not None else text

        if instructions:
            _append_line("[instructions]")
            for e in instructions:
                if not _append_line(f"- {_safe(e.content)}"):
                    break

        if notifications:
            _append_line("[recent-notifications]")
            for e in notifications:
                if not _append_line(f"- {_safe(e.content)}"):
                    break

        if notes:
            _append_line("[notes-index] (call read_memory(topic_key) for full details)")
            for e in notes:
                safe_text = _safe(e.content)
                preview = (
                    safe_text[:INDEX_PREVIEW_CHARS].rstrip() + "…"
                    if len(safe_text) > INDEX_PREVIEW_CHARS
                    else safe_text
                )
                label = e.topic_key or e.category
                if not _append_line(f"- {label}: {preview}"):
                    break

        if tasks:
            _append_line("[active-tasks-index] (call read_memory(topic_key) for full details)")
            for e in tasks:
                safe_text = _safe(e.content)
                preview = (
                    safe_text[:INDEX_PREVIEW_CHARS].rstrip() + "…"
                    if len(safe_text) > INDEX_PREVIEW_CHARS
                    else safe_text
                )
                label = e.topic_key or e.category
                if not _append_line(f"- {label}: {preview}"):
                    break

        lines.append("</user-memory>")
        return "\n".join(lines)

    async def update_memory(
        self,
        auth: AuthContext,
        patch_instruction: str,
        *,
        memory_type: MemoryType = MemoryType.NOTE,
        topic_key: str | None = None,
        category: str = "general",
    ) -> str:
        require_auth(auth)
        threat = scan_memory_content(patch_instruction)
        if threat is not None:
            raise ValidationError(f"memory update blocked by security policy ({threat})")
        cleaned = sanitize_memory_text(patch_instruction)
        if len(cleaned) > MAX_ENTRY_CHARS:
            raise ValidationError(f"memory content exceeds {MAX_ENTRY_CHARS} characters")
        norm_key = _norm_topic_key(topic_key)
        entry, old_id = await self._backend.add_with_supersession(
            auth,
            memory_type=memory_type,
            category=category,
            content=cleaned,
            topic_key=norm_key,
        )
        if old_id is not None:
            return (
                f"Memory updated [{entry.memory_type.value}:{entry.topic_key}] "
                f"(superseded {old_id}): {entry.content}"
            )
        return f"Memory saved [{entry.memory_type.value}]: {entry.content}"

    async def read_memory(self, auth: AuthContext, topic_key: str) -> str:
        require_auth(auth)
        norm_key = _norm_topic_key(topic_key)
        if norm_key is None:
            raise ValidationError("topic_key is required")
        entry = await self._backend.get_active_by_topic(auth, norm_key)
        if entry is None:
            return f"No active memory found for topic_key '{norm_key}'."
        if scan_memory_content(entry.content) is not None:
            return BLOCKED_ENTRY
        return f"[{entry.memory_type.value}:{norm_key}] {entry.content}"

    async def handle_tool_call(
        self, auth: AuthContext, tool_name: str, arguments: Mapping[str, Any]
    ) -> str:
        if "user_id" in arguments:
            raise ValidationError(f"{tool_name} must not receive user_id")
        if tool_name == "read_memory":
            return await self.read_memory(auth, str(arguments.get("topic_key", "")))
        action = str(arguments.get("action", "add")).lower()
        content = str(arguments.get("content", ""))
        topic_key = arguments.get("topic_key")
        mtype = MemoryType(str(arguments.get("memory_type", MemoryType.NOTE.value)))
        category = str(arguments.get("category") or "general")
        if action == "remove":
            norm_key = _norm_topic_key(str(topic_key)) if topic_key else None
            if norm_key:
                existing = await self._backend.get_active_by_topic(auth, norm_key)
                if existing is not None:
                    await self._backend.supersede(auth, existing.id, None)
                    return f"Memory archived [{norm_key}]."
            return "No matching active memory found."
        return await self.update_memory(
            auth,
            content,
            memory_type=mtype,
            topic_key=str(topic_key) if topic_key else None,
            category=category,
        )

    def get_tools(self) -> Sequence[ToolDefinition]:
        return (STRUCTURED_UPDATE_MEMORY_TOOL, READ_MEMORY_TOOL)

    async def consolidate_async(self, auth: AuthContext, session_id: str, turn_id: str) -> None:
        """Offline Dreaming consolidation: dedupe active entries and optionally run LLM merger."""
        require_auth(auth)
        active = await self._backend.list_active(auth)
        if not active:
            return
        if self._consolidator is not None:
            keep = await self._consolidator(auth, list(active))
            keep_ids = {e.id for e in keep if e.user_id == auth.user_id}
            for e in active:
                if e.id not in keep_ids:
                    await self._backend.supersede(auth, e.id, None)
            return
        seen: set[tuple[str, str]] = set()
        for entry in reversed(active):  # newest wins
            key = (entry.memory_type.value, strip_think_blocks(entry.content).casefold())
            if key in seen:
                await self._backend.supersede(auth, entry.id, None)
            else:
                seen.add(key)
