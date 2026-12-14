"""Context-engineering ports: long-term memory and non-destructive compaction."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Protocol, runtime_checkable

from agent_harness.domain.auth import AuthContext
from agent_harness.domain.session import SessionNode
from agent_harness.domain.skill import ToolDefinition


@runtime_checkable
class MemoryPort(Protocol):
    """Pluggable cross-session memory (Full Snapshot / pgvector / tool-based)."""

    async def load_session_snapshot(self, auth: AuthContext) -> str: ...

    async def update_memory(self, auth: AuthContext, patch_instruction: str) -> str: ...

    def get_tools(self) -> Sequence[ToolDefinition]: ...

    async def consolidate_async(self, auth: AuthContext, session_id: str, turn_id: str) -> None: ...


@runtime_checkable
class CompactionPort(Protocol):
    def should_compact(self, path: Sequence[SessionNode], context_window: int) -> bool: ...

    async def compact(
        self,
        auth: AuthContext,
        session_id: str,
        path: Sequence[SessionNode],
        *,
        previous_summary: str | None = None,
    ) -> SessionNode:
        """Return a new ``compaction`` node (with ``first_kept_id``) to append; the
        cut point MUST NOT fall on a ``tool_result`` node."""
        ...
