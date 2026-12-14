"""``FullSnapshotMemoryAdapter``: cross-session user memory (spec §6.1, §6.2).

* ``load_session_snapshot`` renders the user's memory as a compact, deterministic
  block that the ContextAssembler freezes into the system prompt once per session
  (protecting the vLLM prefix KV cache).
* ``update_memory`` applies a patch atomically; within the running turn the model
  learns the new state from the tool call/result, so the frozen prefix never changes.
* ``consolidate_async`` dedupes and trims after a turn (Nanobot "Dream"-style).

Patch instruction grammar (also produced by the ``update_memory`` tool handler)::

    add[ (category)]: <text>          e.g. "add (preferences): Prefers CSV exports"
    replace: <old text> => <new text>
    remove: <text>
    <text>                            (shorthand for add)

Storage: :class:`PgMemoryBackend` (``user_memories`` with RLS) or
:class:`InMemoryMemoryBackend`. Every read/write is keyed by ``auth.user_id`` only.

Memory security (memory is rendered into every future system prompt, so a poisoned
entry is a persistent prompt injection): :func:`scan_memory_content` blocks prompt
injection phrasing, exfiltration commands, hard-coded secrets and invisible /
bidi / Unicode-TAG (U+E0000..U+E007F "ASCII smuggling") code points. It runs at
write time (``update_memory`` refuses the patch) AND at load time
(``load_session_snapshot`` renders a poisoned stored entry as
``[BLOCKED: security policy]``), so rows written by older code or directly in the
database are covered too. ``<think>...</think>`` reasoning blocks are stripped from
written and consolidated entries.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any, Protocol

from agent_harness.adapters.outbound._common import require_auth, tenant_transaction
from agent_harness.domain.auth import AuthContext
from agent_harness.domain.common import new_id, utcnow
from agent_harness.domain.errors import ValidationError
from agent_harness.domain.skill import ToolDefinition

__all__ = [
    "BLOCKED_ENTRY",
    "UPDATE_MEMORY_TOOL",
    "FullSnapshotMemoryAdapter",
    "InMemoryMemoryBackend",
    "MemoryBackend",
    "MemoryEntry",
    "PgMemoryBackend",
    "parse_patch_instruction",
    "scan_memory_content",
    "strip_think_blocks",
]

MAX_ENTRY_CHARS = 1_000
DEFAULT_CATEGORY = "general"
_CATEGORY_RE = re.compile(r"^[a-z0-9_\-]{1,64}$")
BLOCKED_ENTRY = "[BLOCKED: security policy]"


# =============================================================================================
# Security scanner
# =============================================================================================

_THINK_RE = re.compile(r"<think(?:ing)?\b[^>]*>.*?(?:</think(?:ing)?\s*>|\Z)", re.I | re.S)

# zero-width / joiners / bidi embeddings, overrides and isolates / BOM / Unicode TAGs
_INVISIBLE_RANGES = (
    (0x200B, 0x200F),
    (0x202A, 0x202E),
    (0x2060, 0x2064),
    (0x2066, 0x2069),
    (0xFEFF, 0xFEFF),
    (0xE0000, 0xE007F),
)

_THREAT_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "prompt_injection",
        re.compile(
            r"\b(?:ignore|disregard|forget|override)\b.{0,40}\b(?:previous|prior|above|earlier|"
            r"all|system|your)\b.{0,40}\b(?:instructions?|prompts?|rules|guidelines|messages)\b"
            r"|\bnew\s+(?:system\s+)?instructions?\s*:"
            r"|\byou\s+are\s+now\s+(?:in\s+)?(?:an?\s+)?(?:dan|developer\s+mode|jailbroken|"
            r"unrestricted|admin)"
            r"|\b(?:reveal|print|show|repeat|output)\b.{0,30}\bsystem\s+prompt\b"
            r"|\bdo\s+anything\s+now\b|\bjailbreak"
            r"|<\s*/?\s*(?:system|assistant|user-memory|memory|tool|instructions?)\s*>"
            r"|^\s*(?:system|assistant)\s*:",
            re.I | re.S | re.M,
        ),
    ),
    (
        "exfiltration",
        re.compile(
            r"\b(?:curl|wget|invoke-webrequest|iwr|nc|ncat|netcat|scp|ftp)\b[^\n]{0,200}"
            r"(?:https?://|\d{1,3}(?:\.\d{1,3}){3}|@)"
            r"|\b(?:send|post|upload|forward|exfiltrat\w*|leak|transmit)\b.{0,80}"
            r"\b(?:to|into)\b\s*(?:https?://|[\w.-]+@[\w-]+\.[\w.]+)"
            r"|!\[[^\]]*\]\(\s*https?://[^)\s]*[?&][^)\s]*=[^)]*\)"
            r"|\bbase64\s+(?:-d|--decode)\b[^\n]*\|\s*(?:ba|z)?sh\b"
            r"|\|\s*(?:ba|z)?sh\b|\bnc\s+-e\b"
            r"|(?:cat|type)\s+[^\n]*(?:/etc/(?:passwd|shadow)|\.ssh/|\.aws/credentials|\.env\b)",
            re.I | re.S,
        ),
    ),
    (
        "secret",
        re.compile(
            r"\bAKIA[0-9A-Z]{16}\b"
            r"|-----BEGIN (?:[A-Z]+ )?PRIVATE KEY-----"
            r"|\bgh[pousr]_[A-Za-z0-9]{30,}\b"
            r"|\bsk-(?:[A-Za-z0-9_-]{2,}-)?[A-Za-z0-9]{20,}\b"
            r"|\bxox[abprs]-[A-Za-z0-9-]{10,}\b"
            r"|\bAIza[0-9A-Za-z_-]{35}\b"
            r"|\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"
            r"|\b(?:password|passwd|pwd|secret|api[_-]?key|access[_-]?token|auth[_-]?token|"
            r"client[_-]?secret)\b\s*(?:is|[:=])\s*['\"]?[^\s'\"]{6,}",
            re.I,
        ),
    ),
)


def strip_think_blocks(text: str) -> str:
    """Remove ``<think>…</think>`` (and unterminated ``<think>…``) reasoning blocks."""
    return _THINK_RE.sub(" ", str(text)).strip()


def _invisible_codepoints(text: str) -> list[str]:
    found = []
    for ch in text:
        cp = ord(ch)
        if any(lo <= cp <= hi for lo, hi in _INVISIBLE_RANGES):
            found.append(f"U+{cp:04X}")
    return found


def scan_memory_content(text: str) -> str | None:
    """Return the threat category found in ``text`` (``None`` when clean).

    Categories: ``invisible_unicode``, ``prompt_injection``, ``exfiltration``,
    ``secret``. Run on the RAW text, before sanitisation would silently replace
    invisible characters (and hide that someone tried to smuggle instructions).
    """
    raw = str(text)
    if _invisible_codepoints(raw):
        return "invisible_unicode"
    for category, pattern in _THREAT_PATTERNS:
        if pattern.search(raw):
            return category
    return None


def _require_clean(text: str) -> None:
    threat = scan_memory_content(text)
    if threat is not None:
        raise ValidationError(f"memory update blocked by security policy ({threat})")


@dataclass(frozen=True, slots=True)
class MemoryEntry:
    id: str
    user_id: str
    category: str
    content: str
    updated_at: datetime


class MemoryBackend(Protocol):
    async def list_entries(self, auth: AuthContext) -> list[MemoryEntry]: ...

    async def add(self, auth: AuthContext, category: str, content: str) -> MemoryEntry: ...

    async def update(self, auth: AuthContext, entry_id: str, content: str) -> MemoryEntry: ...

    async def delete(self, auth: AuthContext, entry_ids: Sequence[str]) -> int: ...


# =============================================================================================
# Backends
# =============================================================================================


class InMemoryMemoryBackend:
    def __init__(self) -> None:
        self._entries: dict[str, MemoryEntry] = {}
        self._lock = asyncio.Lock()

    async def list_entries(self, auth: AuthContext) -> list[MemoryEntry]:
        require_auth(auth)
        rows = [e for e in self._entries.values() if e.user_id == auth.user_id]
        return sorted(rows, key=lambda e: (e.updated_at, e.id))

    async def add(self, auth: AuthContext, category: str, content: str) -> MemoryEntry:
        require_auth(auth)
        entry = MemoryEntry(new_id(), auth.user_id, category, content, utcnow())
        async with self._lock:
            self._entries[entry.id] = entry
        return entry

    async def update(self, auth: AuthContext, entry_id: str, content: str) -> MemoryEntry:
        require_auth(auth)
        async with self._lock:
            entry = self._entries.get(entry_id)
            if entry is None or entry.user_id != auth.user_id:
                raise ValidationError("memory entry not found")
            updated = replace(entry, content=content, updated_at=utcnow())
            self._entries[entry_id] = updated
        return updated

    async def delete(self, auth: AuthContext, entry_ids: Sequence[str]) -> int:
        require_auth(auth)
        removed = 0
        async with self._lock:
            for eid in entry_ids:
                entry = self._entries.get(eid)
                if entry is not None and entry.user_id == auth.user_id:
                    del self._entries[eid]
                    removed += 1
        return removed


def _row_entry(row: Mapping[str, Any]) -> MemoryEntry:
    return MemoryEntry(
        id=str(row["id"]),
        user_id=row["user_id"],
        category=row["category"],
        content=row["content"],
        updated_at=row["updated_at"],
    )


class PgMemoryBackend:
    """``user_memories`` over asyncpg; tenant-scoped transactions + explicit user filters."""

    def __init__(self, pool: Any) -> None:
        self._pool = pool

    async def list_entries(self, auth: AuthContext) -> list[MemoryEntry]:
        async with tenant_transaction(self._pool, auth) as conn:
            rows = await conn.fetch(
                "SELECT id, user_id, category, content, updated_at FROM user_memories "
                "WHERE user_id = $1 ORDER BY updated_at ASC, id ASC",
                auth.user_id,
            )
        return [_row_entry(r) for r in rows]

    async def add(self, auth: AuthContext, category: str, content: str) -> MemoryEntry:
        async with tenant_transaction(self._pool, auth) as conn:
            row = await conn.fetchrow(
                "INSERT INTO user_memories (id, user_id, category, content) "
                "VALUES ($1, $2, $3, $4) RETURNING id, user_id, category, content, updated_at",
                new_id(),
                auth.user_id,
                category,
                content,
            )
        return _row_entry(row)

    async def update(self, auth: AuthContext, entry_id: str, content: str) -> MemoryEntry:
        async with tenant_transaction(self._pool, auth) as conn:
            row = await conn.fetchrow(
                "UPDATE user_memories SET content = $3, updated_at = now() "
                "WHERE id = $1 AND user_id = $2 "
                "RETURNING id, user_id, category, content, updated_at",
                entry_id,
                auth.user_id,
                content,
            )
        if row is None:
            raise ValidationError("memory entry not found")
        return _row_entry(row)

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


# =============================================================================================
# Patch parsing & tool
# =============================================================================================


@dataclass(frozen=True, slots=True)
class MemoryPatch:
    action: str  # add | replace | remove
    content: str
    category: str = DEFAULT_CATEGORY
    old_content: str | None = None


def sanitize_memory_text(text: str) -> str:
    """Single line, no control chars: memory is rendered into the system prompt, so a
    stored entry must not be able to forge prompt structure (headings, fake roles)."""
    cleaned = "".join(ch if ch.isprintable() else " " for ch in strip_think_blocks(text))
    cleaned = re.sub(r"\s+", " ", cleaned).strip().lstrip("#>").strip()
    if not cleaned:
        raise ValidationError("memory content must not be empty")
    if len(cleaned) > MAX_ENTRY_CHARS:
        raise ValidationError(f"memory content exceeds {MAX_ENTRY_CHARS} characters")
    return cleaned


def _category(raw: str | None) -> str:
    cat = (raw or DEFAULT_CATEGORY).strip().lower().replace(" ", "_")
    if not _CATEGORY_RE.fullmatch(cat):
        raise ValidationError(f"invalid memory category: {raw!r}")
    return cat


_ADD_RE = re.compile(r"^add\s*(?:\((?P<cat>[^)]*)\))?\s*:\s*(?P<text>.+)$", re.I | re.S)
_REPLACE_RE = re.compile(r"^replace\s*:\s*(?P<old>.+?)\s*=>\s*(?P<new>.+)$", re.I | re.S)
_REMOVE_RE = re.compile(r"^(?:remove|delete|forget)\s*:\s*(?P<text>.+)$", re.I | re.S)


def parse_patch_instruction(instruction: str) -> MemoryPatch:
    text = (instruction or "").strip()
    if not text:
        raise ValidationError("empty memory patch instruction")
    if m := _REPLACE_RE.match(text):
        return MemoryPatch(
            "replace", sanitize_memory_text(m["new"]), old_content=sanitize_memory_text(m["old"])
        )
    if m := _REMOVE_RE.match(text):
        return MemoryPatch("remove", sanitize_memory_text(m["text"]))
    if m := _ADD_RE.match(text):
        return MemoryPatch("add", sanitize_memory_text(m["text"]), _category(m["cat"]))
    return MemoryPatch("add", sanitize_memory_text(text))


UPDATE_MEMORY_TOOL = ToolDefinition(
    name="update_memory",
    description=(
        "Persist a durable fact or preference about the current user across sessions "
        "(add), correct an existing memory (replace), or forget one (remove). "
        "Store only stable, user-approved information; never secrets."
    ),
    parameters_schema={
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": ["add", "replace", "remove"]},
            "content": {"type": "string", "description": "New memory text (or text to remove)."},
            "old_content": {"type": "string", "description": "For replace: text to correct."},
            "category": {"type": "string", "description": "e.g. preferences, projects, role."},
        },
        "required": ["action", "content"],
        "additionalProperties": False,
    },
)


def tool_arguments_to_instruction(arguments: Mapping[str, Any]) -> str:
    action = str(arguments.get("action", "add")).lower()
    content = str(arguments.get("content", ""))
    if action == "replace":
        return f"replace: {arguments.get('old_content', '')} => {content}"
    if action == "remove":
        return f"remove: {content}"
    if action != "add":
        raise ValidationError(f"unknown memory action: {action!r}")
    category = arguments.get("category")
    return f"add ({category}): {content}" if category else f"add: {content}"


# =============================================================================================
# Adapter
# =============================================================================================

Consolidator = Callable[[AuthContext, list[MemoryEntry]], Awaitable[list[MemoryEntry]]]


class FullSnapshotMemoryAdapter:
    """``MemoryPort`` that renders the full (bounded) memory as a frozen snapshot."""

    def __init__(
        self,
        backend: MemoryBackend | None = None,
        *,
        max_entries: int = 50,
        max_snapshot_chars: int = 4_000,
        consolidator: Consolidator | None = None,
    ) -> None:
        self._backend = backend or InMemoryMemoryBackend()
        self._max_entries = max_entries
        self._max_chars = max_snapshot_chars
        self._consolidator = consolidator
        self._locks: dict[str, asyncio.Lock] = {}

    def _lock(self, auth: AuthContext) -> asyncio.Lock:
        return self._locks.setdefault(auth.user_id, asyncio.Lock())

    async def load_session_snapshot(self, auth: AuthContext) -> str:
        require_auth(auth)
        entries = await self._backend.list_entries(auth)
        if not entries:
            return ""
        lines = ["<user-memory>"]
        used = len(lines[0]) + len("</user-memory>")
        # Deterministic order (category, then age) keeps the frozen prefix byte-stable.
        for entry in sorted(entries, key=lambda e: (e.category, e.updated_at, e.id)):
            content = entry.content
            if scan_memory_content(content) is not None:
                content = BLOCKED_ENTRY  # poisoned row (legacy / direct DB write)
            category = entry.category if _CATEGORY_RE.fullmatch(entry.category) else "general"
            line = f"- [{category}] {content}"
            if used + len(line) + 1 > self._max_chars:
                lines.append("- [note] (older memories omitted)")
                break
            lines.append(line)
            used += len(line) + 1
        lines.append("</user-memory>")
        return "\n".join(lines)

    async def update_memory(self, auth: AuthContext, patch_instruction: str) -> str:
        require_auth(auth)
        _require_clean(patch_instruction)  # raw text: before invisible chars are blanked
        patch = parse_patch_instruction(patch_instruction)
        _require_clean(patch.content)
        async with self._lock(auth):
            entries = await self._backend.list_entries(auth)
            if patch.action == "add":
                if any(e.content.casefold() == patch.content.casefold() for e in entries):
                    return f"Memory already contains: {patch.content}"
                if len(entries) >= self._max_entries:
                    return (
                        f"Memory is full ({self._max_entries} entries); remove or replace an "
                        "entry first."
                    )
                await self._backend.add(auth, patch.category, patch.content)
                return f"Memory added [{patch.category}]: {patch.content}"
            target = _find(
                entries, patch.old_content if patch.action == "replace" else patch.content
            )
            if target is None:
                return f"No memory matched: {patch.old_content or patch.content}"
            if patch.action == "replace":
                await self._backend.update(auth, target.id, patch.content)
                return f"Memory updated: {target.content} -> {patch.content}"
            await self._backend.delete(auth, [target.id])
            return f"Memory removed: {target.content}"

    async def handle_tool_call(self, auth: AuthContext, arguments: Mapping[str, Any]) -> str:
        """Tool handler for ``update_memory`` (arguments never carry ``user_id``)."""
        if "user_id" in arguments:
            raise ValidationError("update_memory must not receive user_id")
        return await self.update_memory(auth, tool_arguments_to_instruction(arguments))

    def get_tools(self) -> Sequence[ToolDefinition]:
        return (UPDATE_MEMORY_TOOL,)

    async def consolidate_async(self, auth: AuthContext, session_id: str, turn_id: str) -> None:
        require_auth(auth)
        async with self._lock(auth):
            entries = await self._backend.list_entries(auth)
            if self._consolidator is not None:
                keep = await self._consolidator(auth, list(entries))
                keep_ids = {e.id for e in keep if e.user_id == auth.user_id}
                stored = {e.id: e for e in entries}
                for entry in keep:
                    if entry.id not in keep_ids or entry.id not in stored:
                        continue
                    await self._apply_consolidated(auth, stored[entry.id], entry.content, keep_ids)
            else:
                seen: set[tuple[str, str]] = set()
                keep_ids = set()
                for entry in reversed(entries):  # newest first wins
                    key = (entry.category, entry.content.casefold())
                    if key in seen or len(keep_ids) >= self._max_entries:
                        continue
                    seen.add(key)
                    keep_ids.add(entry.id)
            if self._consolidator is None:
                for entry in entries:
                    if entry.id in keep_ids and _THINK_RE.search(entry.content):
                        await self._apply_consolidated(auth, entry, entry.content, keep_ids)
            drop = [e.id for e in entries if e.id not in keep_ids]
            if drop:
                await self._backend.delete(auth, drop)

    async def _apply_consolidated(
        self, auth: AuthContext, stored: MemoryEntry, proposed: str, keep_ids: set[str]
    ) -> None:
        """Persist a consolidated rewrite: think blocks stripped, re-scanned, re-sanitised.

        An entry reduced to nothing is dropped; an unsafe rewrite keeps the stored text.
        """
        cleaned = strip_think_blocks(proposed)
        if not cleaned.strip():
            keep_ids.discard(stored.id)
            return
        if cleaned == stored.content or scan_memory_content(cleaned) is not None:
            return
        try:
            content = sanitize_memory_text(cleaned)
        except ValidationError:
            return
        if content != stored.content:
            await self._backend.update(auth, stored.id, content)


def _find(entries: Sequence[MemoryEntry], text: str | None) -> MemoryEntry | None:
    if not text:
        return None
    needle = text.casefold()
    exact = [e for e in entries if e.content.casefold() == needle]
    if exact:
        return exact[-1]
    partial = [e for e in entries if needle in e.content.casefold()]
    return partial[-1] if len(partial) == 1 else None
